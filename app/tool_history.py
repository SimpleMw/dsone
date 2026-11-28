"""
工具轨迹的跨轮历史治理（Tool Result History / Microcompact）。

背景：agent_loop 的 `work` 本来就是标准 function calling 协议形态
（assistant(tool_calls) 紧跟 N 条 role=tool），但它只在**当轮循环内**回喂模型；
save_context 只落最终那段 assistant 文字。于是下一轮模型看不到「上轮跑了什么、
stdout 是什么」，只看得到自己上轮的文字结论，追问时就会顺着编。

本模块负责把本轮轨迹以标准协议写回历史，并同时解决写回带来的膨胀问题。
业界（Claude Code microcompact / Anthropic clear_tool_uses / Cline auto compact）
收敛出的做法在这里对应三件事：

  1) 落盘时就紧凑化：单条 tool 结果保留首尾 + 省略标记，全文指向
     agent-history.json（context offloading）。本轮回喂模型仍用完整结果，
     截断只作用于「历史副本」，不影响本轮执行。
  2) 旧结果占位化：只保留最近 keep_recent_rounds 轮完整结果，更早的
     换成固定占位符 —— **保留消息数量、角色序列与 tool_call_id 配对**，
     不删除消息（占位符优于删除，前缀位置不漂移）。
  3) 衰减是永久的：占位化直接写回磁盘（merge 按 id 覆盖），一旦变占位就
     不再变回去，因此每轮最多只有「刚跌出窗口那一组」发生一次分叉，
     不会每轮都重写历史把缓存打废。

一个 API round 的轨迹 = 一条 assistant(tool_calls) + 其后所有 role=tool，
是裁剪 / 衰减的**原子单位**，绝不拆开配对（换 vLLM / OpenAI 严格后端时不 400）。

注意：本模块只产出「发给模型的历史消息」，与 file_diff 的旁路铁律互不干涉 ——
diff 数据永远不进这里的 content。
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import steering as steer_mod

# ----------------------- 默认配置 -----------------------
DEFAULT_TOOL_HISTORY_CONFIG: dict[str, Any] = {
    # 总开关：关掉后不落盘轨迹、也不做衰减（回到旧行为）
    "enabled": True,
    # 落盘时单条 tool 结果正文上限（字符）。超出则保留首尾 + 省略标记。
    "max_result_chars": 2000,
    # 落盘时单条 tool_calls.arguments 上限；超出则裁短过长的字符串值，
    # 保持合法 JSON 与真实字段名（旧实现整体换成 {"_note":...} 占位对象，
    # 会被模型当成参数模板照抄，见 compact_arguments 的说明）。
    "max_arguments_chars": 1000,
    # 只保留最近 N 轮完整结果，更早的占位化；0 = 不衰减（只做 1 的截断）
    "keep_recent_rounds": 2,
    # 截断时首段占比（其余给尾段；stdout 的报错常在尾部）
    "head_ratio": 0.6,
}

# 固定常量文本：跨轮逐 token 一致，不能带时间戳 / 随机数。
# 带 call_id 只是为了让多条占位消息彼此可区分；call_id 落盘后即固定。
RESULT_PLACEHOLDER_PREFIX = "【历史工具输出已略去"
RESULT_NOTE = "完整输出见本会话 agent-history.json 中对应 call_id 的记录；本轮如需引用请重新执行工具"
CLIP_MARK = "…【中间省略 {n} 字符；完整输出见 agent-history.json】…"
# 旧版占位对象：**只用于兼容已落盘的旧会话 + 检测模型照抄**，新代码不再生成。
# 实测两次（会话 22-24-47 / 22-51-37）：旧轮 assistant(tool_calls).arguments 被换成
# 一个没有任何真实字段的 {"_note": ...}，模型下一轮会把它当参数模板原样输出，
# 于是第一条工具调用直接失败、白费一轮。现在参数改为「裁短但保留真实字段名」。
ARGUMENTS_PLACEHOLDER = json.dumps(
    {"_note": "历史工具调用参数已略去；完整参数见同轮 role=tool 的 _history.file"
              "（agent-history.json）中该 call_id 的 arguments / arguments_raw"},
    ensure_ascii=False)
# 旧会话磁盘里已经是这个文案，衰减时同样视为「已占位」，避免每轮重写前缀
LEGACY_ARGUMENTS_PLACEHOLDER = json.dumps(
    {"_note": "历史工具调用参数已略去，详见 agent-history.json"}, ensure_ascii=False)
ARGUMENTS_PLACEHOLDERS = (ARGUMENTS_PLACEHOLDER, LEGACY_ARGUMENTS_PLACEHOLDER)
# 原始 arguments 压根不是合法 JSON（模型输出了裸控制字符、或旧版裁剪把结构
# 切坏）时的落盘兜底。必须是合法 JSON、带真实字段名、不含 _note（模型会照抄
# 占位对象），并告诉模型去哪取全文。
BROKEN_ARGUMENTS_FALLBACK = json.dumps(
    {"command": "（历史工具调用参数无法解析；完整参数见 agent-history.json "
                "中该 call_id 的 arguments_raw，本轮请重新填写）"},
    ensure_ascii=False)
# 配对修复时给缺失结果补的固定正文
MISSING_RESULT = "【该工具结果已在上下文裁剪中略去】"


def is_arguments_placeholder(value: Any) -> bool:
    """判断 tool_calls.arguments 是否是「历史参数占位对象」。

    衰减后的占位符是合法 JSON，模型偶尔会把它当成参数模板原样输出
    （一个真实字段都没有）。直接执行只会得到「关键词为空 / 命令为空」这类
    泛泛错误，模型往往要连错好几轮才醒过来。这里同时接受原始字符串与已
    解析 dict，覆盖两代固定文案，并宽松识别模型少写空格 / 改写后缀的变体
    （照抄时常见，例如紧凑写法 {"_note":"..."}）。
    """
    if isinstance(value, str):
        text = value.strip()
        if text in ARGUMENTS_PLACEHOLDERS:
            return True
        try:
            value = json.loads(text)
        except (TypeError, ValueError):
            return False
    if not isinstance(value, dict):
        return False
    note = value.get("_note")
    return (isinstance(note, str) and bool(note.strip())
            and ("历史工具调用参数已略去" in note
                 or "占位" in note
                 or "agent-history" in note))

# ----------------------- 历史输出的「可检索侧」 -----------------------
# context.json 里 tool 消息本来就有 tool_call_id / id（含 call_id），但 chat
# template 只把 content 渲染给模型 —— 模型看不见这些协议字段，也就无从定位全文。
# 因此把定位信息注入 **content 内部**（合法 JSON 的 _history 字段）：
#   · call_id —— 在 agent-history.json 里精确定位那一次 run_bash；
#   · msg_id  —— by_message 的键（= 本轮最终 assistant 的 id）；
#   · file    —— agent-history.json 的绝对路径，模型可直接用 run_bash 读；
#   · command —— 当时的命令。工具输出即使被占位化，模型仍知道该重跑什么；
#                 旧版 _note 参数占位也靠它还原成带真实字段名的参数。
# 全部字段在落盘时即固定，不含时间戳 / 随机数，逐 token 稳定、不破坏前缀缓存。
HISTORY_KEY = "_history"
DEFAULT_HISTORY_FILE = "agent-history.json"
HISTORY_PATH_HINT = ("by_message[msg_id].tools[call_id].arguments / "
                     ".arguments_raw / .stdout / .stderr")
HISTORY_HINT = ("完整输出不在上下文里；需要全文时用 run_bash 读 _history.file，"
                "在 by_message[msg_id].tools 中按 call_id 取 arguments（完整调用参数）/ "
                "arguments_raw（原始参数字符串）/ stdout / stderr；"
                "也可重新执行 _history.command 取本轮新结果")
MAX_HISTORY_COMMAND_CHARS = 300


def build_history_meta(*, call_id: str, msg_id: str, file: str,
                       command: str = "") -> dict[str, str]:
    """构造一条固定的历史输出定位元数据（无时间戳，可逐 token 复现）。"""
    cmd = str(command or "")
    if len(cmd) > MAX_HISTORY_COMMAND_CHARS:
        cmd = cmd[:MAX_HISTORY_COMMAND_CHARS] + "…【命令过长已截断】"
    return {
        "call_id": str(call_id or ""),
        "msg_id": str(msg_id or ""),
        "file": str(file or DEFAULT_HISTORY_FILE),
        "command": cmd,
        "path": HISTORY_PATH_HINT,
        "hint": HISTORY_HINT,
    }


def inject_history(content: str, meta: dict) -> str:
    """把定位元数据写进 tool 结果正文；JSON 结果保持合法 JSON。"""
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        obj = None
    if isinstance(obj, dict):
        obj[HISTORY_KEY] = meta
        return json.dumps(obj, ensure_ascii=False)
    return (content or "") + "\n【历史工具输出定位】" + json.dumps(meta, ensure_ascii=False)


def extract_history(content: Any) -> dict:
    """从历史 tool 结果里取回 _history；旧格式 / 非 JSON 返回空 dict。"""
    if not isinstance(content, str):
        return {}
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        return {}
    if isinstance(obj, dict) and isinstance(obj.get(HISTORY_KEY), dict):
        return obj[HISTORY_KEY]
    return {}


# ----------------------- 完整参数的旁路落盘 -----------------------
# context.json 里的 arguments 会被紧凑 / 占位化，但**完整参数**必须留一份可回溯：
# 写进 agent-history.json 的 tools[]（只给人 / 模型按需查，不进模型上下文）。
# 父任务（server.sse_agent）与子任务（agent_loop.sub_sse）共用这个构造函数，
# 避免两处字段漂移；_history.path / 占位符文案都指向下面这两个字段名。
def tool_entry_from_event(event: dict) -> dict:
    """把一条 tool_call SSE 事件转成 agent-history.json 的 tools 记录。

    完整参数以两种形态保存：
      arguments      —— 解析后的 dict，模型 / 人直接读；
      arguments_raw  —— 模型输出的原始 arguments 字符串，一字不改，可精确复现。
    """
    e = event if isinstance(event, dict) else {}
    args = e.get("arguments")
    raw = e.get("arguments_raw")
    if not isinstance(raw, str) or not raw:
        raw = (args if isinstance(args, str)
               else json.dumps(args if args is not None else {}, ensure_ascii=False))
    if not isinstance(args, dict):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        args = parsed if isinstance(parsed, dict) else {"_raw": raw}
    return {
        "call_id": str(e.get("call_id") or ""),
        "name": str(e.get("name") or "run_bash"),
        "command": str(e.get("command") or ""),
        "command_kind": str(e.get("command_kind") or ""),
        "at": str(e.get("at") or ""),
        "arguments": args,
        "arguments_raw": raw,
    }


def placeholder_text(tool_message: dict) -> str:
    """生成带定位信息的占位符。

    旧占位符（纯 RESULT_NOTE）判定仍靠 RESULT_PLACEHOLDER_PREFIX，
    幂等与前缀稳定性不变；新占位符额外带 call_id / file / command，
    让模型即使看不到完整输出也知道「去哪取、该重跑什么」。
    """
    t = tool_message if isinstance(tool_message, dict) else {}
    cid = str(t.get("tool_call_id") or t.get("call_id") or "")
    hist = extract_history(t.get("content"))
    f = str(hist.get("file") or DEFAULT_HISTORY_FILE)
    mid = str(hist.get("msg_id") or "")
    cmd = str(hist.get("command") or "")
    parts = [RESULT_PLACEHOLDER_PREFIX + (f"（call_id={cid}）" if cid else "") + "：",
             f"完整输出与完整调用参数见 {f} 的 by_message[\"{mid}\"].tools[call_id={cid}]"
             f"（stdout / stderr / arguments / arguments_raw）；"]
    if cmd:
        parts.append(f"当时命令：{cmd}；")
    parts.append("本轮如需引用请重新执行工具，或用 run_bash 按上述路径读取全文】")
    return "".join(parts)


def effective_config(*configs: dict | None) -> dict[str, Any]:
    """按优先级合并多个配置源（后者覆盖前者）到完整配置 dict。

    服务端 CONTEXT_CONFIG 与前端 context_config 可能只带部分字段，
    这里统一补齐默认值，避免 KeyError / 前端覆盖后字段丢失。
    """
    out = dict(DEFAULT_TOOL_HISTORY_CONFIG)
    for cfg in configs:
        if not isinstance(cfg, dict):
            continue
        # 同时兼容两种入参：完整 context 配置（含 tool_history 子段）
        # 与已被本函数展开过的配置（字段就在顶层）。后者会在 compact_trace /
        # decay_old_tool_results 里再次传入，不能再当成「没有配置」而回落默认。
        nested = cfg.get("tool_history")
        src = nested if isinstance(nested, dict) else cfg
        for k, v in src.items():
            if k in out and v is not None:
                out[k] = v
    # 类型收敛：脏配置不能把后续逻辑带崩
    for key in ("max_result_chars", "max_arguments_chars", "keep_recent_rounds"):
        try:
            out[key] = max(0, int(out[key]))
        except (TypeError, ValueError):
            out[key] = DEFAULT_TOOL_HISTORY_CONFIG[key]
    try:
        r = float(out.get("head_ratio") or 0.6)
        out["head_ratio"] = min(0.9, max(0.1, r))
    except (TypeError, ValueError):
        out["head_ratio"] = 0.6
    out["enabled"] = out.get("enabled") is not False
    return out


def clip_text(text: str, limit: int, head_ratio: float = 0.6) -> str:
    """保留首尾、中间用固定格式省略标记替换。"""
    if not isinstance(text, str) or limit <= 0 or len(text) <= limit:
        return text if isinstance(text, str) else str(text or "")
    head = max(1, int(limit * head_ratio))
    tail = max(1, limit - head)
    omitted = len(text) - head - tail
    return text[:head] + "\n" + CLIP_MARK.format(n=omitted) + "\n" + text[-tail:]


def compact_result(content: str, limit: int, head_ratio: float = 0.6) -> str:
    """紧凑化一条 role=tool 的正文。

    run_bash 返回的是 JSON 字符串：优先解析后对 stdout / stderr 分别截断，
    **保持合法 JSON 结构**（模型与 chat template 都可能解析它），其余字段
    原样保留。非 JSON（其它工具 / 异常文本）按纯文本首尾截断。
    """
    if not isinstance(content, str):
        content = str(content or "")
    if limit <= 0 or len(content) <= limit:
        return content
    try:
        obj = json.loads(content)
    except (TypeError, ValueError):
        return clip_text(content, limit, head_ratio)
    if not isinstance(obj, dict):
        return clip_text(content, limit, head_ratio)
    long_keys = [k for k in ("stdout", "stderr", "result", "error", "output")
                 if isinstance(obj.get(k), str) and obj[k]]
    if not long_keys:
        return clip_text(content, limit, head_ratio)
    # 其它字段（env / ok / exit_code / truncated …）的开销先从预算里扣掉
    rest = {k: v for k, v in obj.items() if k not in long_keys}
    base = len(json.dumps(rest, ensure_ascii=False))
    budget = max(200, limit - base - 64)
    total = sum(len(obj[k]) for k in long_keys) or 1
    for k in long_keys:
        share = max(120, int(budget * len(obj[k]) / total))
        if len(obj[k]) > share:
            obj[k] = clip_text(obj[k], share, head_ratio)
    out = json.dumps(obj, ensure_ascii=False)
    # 极端情况（很多短字段）仍超限时再整体截一次，宁可破坏 JSON 也不爆窗
    return out if len(out) <= limit * 1.5 else clip_text(out, limit, head_ratio)


def _clip_json_value(value: Any, budget: int) -> Any:
    """递归裁短嵌套结构里的长字符串值。

    run_tasks 的参数把长文本藏在 tasks[].instruction，只看顶层字符串会漏掉，
    进而误走「整段当纯文本截断」的兜底分支 —— 那会插入裸换行、把合法 JSON
    切成非法 JSON，llama.cpp 的 chat template 随后拒绝整个会话（400）。
    省略标记夹在字符串值内部，由 json.dumps 统一转义，不产生裸控制字符。
    """
    if isinstance(value, str):
        if len(value) <= budget:
            return value
        head = max(1, int(budget * 0.6))
        tail = max(1, budget - head)
        omitted = len(value) - head - tail
        if omitted <= 0:
            return value[:head] + value[-tail:]
        return value[:head] + CLIP_MARK.format(n=omitted) + value[-tail:]
    if isinstance(value, list):
        share = max(60, budget // max(1, len(value)))
        return [_clip_json_value(x, share) for x in value]
    if isinstance(value, dict):
        share = max(60, budget // max(1, len(value)))
        return {k: _clip_json_value(x, share) for k, x in value.items()}
    return value


def compact_arguments(arguments: str, limit: int) -> tuple[str, bool]:
    """tool_calls.function.arguments 超长时递归裁短字符串值，保持合法 JSON。

    **不变量：返回值必须是合法 JSON**。chat template 会解析历史里的每一条
    tool_calls.arguments，任何一条非法都会让整次请求 400。旧实现在
    「解析失败 / 非 dict / 顶层无长字符串」三种情况下直接 clip_text 整段
    JSON 文本，插入裸 LF —— 已实测导致会话完全不可用，故全部取消。
    """
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    if limit <= 0 or len(arguments) <= limit:
        return arguments, False
    try:
        obj = json.loads(arguments)
    except (TypeError, ValueError):
        # 模型偶尔在参数字符串里输出裸换行；先把真实控制字符转成合法转义再试。
        repaired = (arguments.replace("\r", "\\r")
                              .replace("\n", "\\n")
                              .replace("\t", "\\t"))
        try:
            obj = json.loads(repaired)
        except (TypeError, ValueError):
            return BROKEN_ARGUMENTS_FALLBACK, True
    for scale in (1.0, 0.5, 0.25):
        budget = max(120, int((limit - 64) * scale))
        out = json.dumps(_clip_json_value(obj, budget), ensure_ascii=False)
        try:
            json.loads(out)
        except (TypeError, ValueError):
            return BROKEN_ARGUMENTS_FALLBACK, True
        if len(out) <= limit * 1.5:
            return out, True
    return BROKEN_ARGUMENTS_FALLBACK, True


# ----------------------- 本轮轨迹 → 可落盘消息 -----------------------
def compact_trace(trace: list[dict], *, assistant_id: str,
                  cfg: dict[str, Any] | None = None,
                  history_file: str = DEFAULT_HISTORY_FILE) -> list[dict]:
    """把 agent_loop 导出的本轮原始轨迹转成可落盘的标准协议消息。

    - 每条消息带**稳定 id**（merge 按 id 去重，重复保存不会重复追加）；
    - tool 结果 / arguments 按配置紧凑化（只影响历史副本）；
    - 每条 tool 结果的 content 里注入 `_history`（call_id / msg_id / 绝对路径 /
      当时命令），模型据此可按需回取完整 stdout，而不是只能看到紧凑版；
    - 只保留协议必需字段 + 少量固定元数据，不带任何 SSE/展示字段。
    """
    conf = effective_config(cfg)
    if not conf["enabled"] or not trace:
        return []
    out: list[dict] = []
    group_no = 0
    tool_no = 0
    # call_id -> 当时的命令。arguments 可能被占位化，命令必须另外留一份，
    # 否则旧轮的模型连「该重新执行什么」都不知道。
    command_by_call: dict[str, str] = {}
    for raw in trace:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role")
        if steer_mod.is_steer_message(raw):
            # 回合内引导：按发生顺序原样保留（只留协议字段，不带 SSE / 展示数据）。
            # 这样 context.json 里 steer 落在「第 N 轮 tool 结果之后、第 N+1 轮
            # 轨迹之前」，与模型本轮实际看见的顺序逐条一致 —— 下一轮前缀才对得上。
            out.append({k: v for k, v in raw.items()
                        if k in ("id", "role", "content", "include_in_context")})
            continue
        if role == "assistant" and raw.get("tool_calls"):
            group_no += 1
            calls = []
            for tc in raw.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = dict(tc.get("function") or {})
                raw_args = str(fn.get("arguments") or "")
                cid = str(tc.get("id") or "")
                try:
                    parsed = json.loads(raw_args)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict) and cid:
                    command_by_call[cid] = str(parsed.get("command")
                                               or parsed.get("cmd")
                                               or parsed.get("query") or "")
                args, _ = compact_arguments(raw_args, conf["max_arguments_chars"])
                fn["arguments"] = args
                calls.append({"id": cid,
                              "type": "function",
                              "function": {"name": str(fn.get("name") or ""),
                                           "arguments": args}})
            if not calls:
                continue
            out.append({
                "id": f"{assistant_id}:tc:{group_no}",
                "role": "assistant",
                "content": str(raw.get("content") or ""),
                "tool_calls": calls,
                "include_in_context": True,
            })
        elif role == "tool":
            tool_no += 1
            call_id = str(raw.get("tool_call_id") or f"call_{tool_no}")
            meta = build_history_meta(
                call_id=call_id, msg_id=assistant_id, file=history_file,
                command=command_by_call.get(call_id, ""))
            # 先扣掉定位元数据的体积再紧凑化，保证总长仍在预算内
            meta_size = len(json.dumps(meta, ensure_ascii=False))
            budget = max(200, conf["max_result_chars"] - meta_size - 24)
            content = compact_result(str(raw.get("content") or ""),
                                     budget, conf["head_ratio"])
            out.append({
                "id": f"{assistant_id}:tool:{call_id}",
                "role": "tool",
                "tool_call_id": call_id,
                "call_id": call_id,      # context.json 里可直接按 call_id 检索
                "content": inject_history(content, meta),
                "include_in_context": True,
            })
    return out


# ----------------------- 分组（API round 原子单位） -----------------------
def tool_rounds(messages: list[dict]) -> list[dict[str, Any]]:
    """把消息序列按 API round 切成工具轨迹组。

    返回 [{"start": i, "end": j, "ids": [...], "tool_idx": [...]}]
    （end 为开区间）。一组 = 一条 assistant(tool_calls) + 其后连续的
    role=tool 消息。普通消息不在任何组内。
    """
    rounds: list[dict[str, Any]] = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant" \
                or not m.get("tool_calls"):
            i += 1
            continue
        ids = [str(tc.get("id") or "")
               for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)]
        tool_idx: list[int] = []
        j = i + 1
        while j < n and isinstance(messages[j], dict) \
                and messages[j].get("role") == "tool":
            tool_idx.append(j)
            j += 1
        rounds.append({"start": i, "end": j, "ids": ids, "tool_idx": tool_idx})
        i = j
    return rounds


# 旧版衰减生成的占位正文不是 JSON（extract_history 取不到），但用固定句式
# 「当时命令：…；本轮如需引用」保留了命令，用它把 _note 参数还原成真实形态。
_PLACEHOLDER_COMMAND_RE = re.compile(r"当时命令：(.*?)；本轮如需引用", re.S)
# 还原时按工具名填首要字段名；目的只是消除「没有任何真实字段」的畸形模板，
# 不承诺历史调用可以直接重放（模型本就不该照抄历史参数）。
_ARGUMENT_RESTORE_KEY = {
    "run_bash": "command", "run_code": "code", "run_tasks": "tasks",
    "websearch": "query", "webfetch": "url", "load_skill": "name",
    "mcp_tools": "action",
}
# 有一类轮次取不到命令：模型照抄占位符后被服务端拦截，同轮 tool 结果是纯错误
# JSON（没有 _history.command，也没有「当时命令：…」）。宁可给一个字段名正确、
# 值明确标注历史的无害参数，也不把没有任何真实字段的 {"_note": ...} 留成模板。
_ARGUMENT_RESTORE_FALLBACK = {
    "run_bash": "echo '（历史工具调用参数已略去；本轮请填写真实命令）'",
}
_ARGUMENT_RESTORE_FALLBACK_TEXT = "（历史参数已略去；本轮请重新填写）"


def _history_command(tool_message: dict) -> str:
    """从一条 role=tool 消息取回当时命令（JSON _history 或旧版占位正文）。"""
    t = tool_message if isinstance(tool_message, dict) else {}
    content = str(t.get("content") or "")
    cmd = str(extract_history(content).get("command") or "").strip()
    if not cmd:
        m = _PLACEHOLDER_COMMAND_RE.search(content)
        cmd = m.group(1).strip() if m else ""
    # 截断过的命令重放会失败，宁可保留占位让兜底拦截提示重填。
    if "已截断" in cmd or cmd.endswith("…"):
        return ""
    return cmd


def restore_legacy_argument_placeholders(messages: list[dict]) -> tuple[list[dict], int]:
    """把旧版 ``{"_note": ...}`` 参数占位还原成带真实字段名的 JSON，幂等。

    衰减是永久写盘的：生成逻辑改了，旧会话磁盘里的占位仍在，模型照样会照抄。
    同轮 role=tool 正文里存着当时的真实命令，用它构造 ``{"command": ...}``
    之类的正常参数对象，畸形模板就不存在了。取不到完整命令时保留原样，
    由 agent_loop._placeholder_arguments_result 继续兜底。
    """
    out = list(messages)
    # 历史脏数据防线：旧版 compact_arguments 会把整段 JSON 当纯文本截断并插入
    # 裸换行，落盘后这条 assistant(tool_calls).arguments 永远解析失败，
    # llama.cpp chat template 会拒绝整个会话（400）。这里在消息序列定稿前把
    # 任何非法 arguments 降级成合法 _note 占位，下面的还原逻辑随即把它换成
    # 带真实字段名的参数。幂等：已是合法 JSON 的消息不会被碰。
    for i, m in enumerate(out):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        calls = m.get("tool_calls")
        if not isinstance(calls, list):
            continue
        new_calls = None
        for j, tc in enumerate(calls):
            if not isinstance(tc, dict):
                continue
            a = (tc.get("function") or {}).get("arguments")
            if a is None:
                continue
            try:
                if isinstance(a, str):
                    json.loads(a)
                elif not isinstance(a, (dict, list)):
                    raise ValueError("arguments is not a JSON value")
                continue
            except (TypeError, ValueError):
                pass
            if new_calls is None:
                new_calls = [dict(x) if isinstance(x, dict) else {} for x in calls]
            fn = dict(new_calls[j].get("function") or {})
            fn["arguments"] = LEGACY_ARGUMENTS_PLACEHOLDER
            new_calls[j]["function"] = fn
        if new_calls is not None:
            m = dict(m)
            m["tool_calls"] = new_calls
            out[i] = m

    changed = 0
    for i, m in enumerate(out):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        calls = m.get("tool_calls")
        if not isinstance(calls, list) or not any(
                is_arguments_placeholder((tc.get("function") or {}).get("arguments"))
                for tc in calls if isinstance(tc, dict)):
            continue
        cmd = ""
        for nxt in out[i + 1:]:
            if not isinstance(nxt, dict) or nxt.get("role") != "tool":
                break
            cmd = _history_command(nxt)
            if cmd:
                break
        new_calls = []
        dirty = False
        for tc in calls:
            t = dict(tc) if isinstance(tc, dict) else {}
            fn = dict(t.get("function") or {})
            if is_arguments_placeholder(fn.get("arguments")):
                name = str(fn.get("name") or "")
                key = _ARGUMENT_RESTORE_KEY.get(name, "command")
                value = (cmd or _ARGUMENT_RESTORE_FALLBACK.get(name)
                         or _ARGUMENT_RESTORE_FALLBACK_TEXT)
                fn["arguments"] = json.dumps({key: value}, ensure_ascii=False)
                dirty = True
            t["function"] = fn
            new_calls.append(t)
        if dirty:
            m = dict(m)
            m["tool_calls"] = new_calls
            out[i] = m
            changed += 1
    return out, changed


def decay_old_tool_results(messages: list[dict], *,
                           cfg: dict[str, Any] | None = None) -> tuple[list[dict], int]:
    """把跌出窗口的旧工具结果永久占位化（原地替换列表元素，不修改原 dict）。

    返回 (新列表, 被改写的消息数)。已经是占位符的消息会跳过 —— 衰减只发生
    一次，写回磁盘后形态永久稳定，不会每轮反复重写前缀。

    **只占位化 role=tool 的结果，不再动 assistant(tool_calls).arguments**：
    旧实现把它换成 {"_note": ...}，模型下一轮照抄成没有任何真实字段的调用
    （会话 22-24-47 / 22-51-37 实测两次）。参数体积远小于 stdout，保留真实
    字段名几乎不增加上下文，却省掉一整轮纠错。
    """
    conf = effective_config(cfg)
    keep = int(conf["keep_recent_rounds"])
    # 旧会话磁盘里的 _note 参数先还原（幂等）。放在 enabled / keep 判断之前：
    # 即便本轮不衰减，也不能让畸形参数模板继续出现在发给模型的历史里。
    out, changed = restore_legacy_argument_placeholders(messages)
    rounds = tool_rounds(out)
    if not conf["enabled"] or keep <= 0 or len(rounds) <= keep:
        return out, changed
    for r in rounds[:-keep]:
        for idx in r["tool_idx"]:
            t = out[idx]
            if not isinstance(t, dict):
                continue
            content = str(t.get("content") or "")
            if content.startswith(RESULT_PLACEHOLDER_PREFIX):
                continue
            # 占位符里保留 call_id / 文件路径 / 当时命令，
            # 让「看不到全文」的模型仍然知道去哪取、该重跑什么。
            t = dict(t)
            t["content"] = placeholder_text(t)
            out[idx] = t
            changed += 1
    return out, changed


# ----------------------- 前端请求 ↔ 磁盘轨迹同步 -----------------------
def merge_disk_trace(incoming: list[dict], disk: list[dict]) -> list[dict]:
    """把后端落盘、但前端内存里没有的工具轨迹补进本轮请求。

    为什么需要：前端的 `messages` 是它自己渲染时 push 的 user/assistant，
    后端 finally 往 context.json 写的 assistant(tool_calls) / role=tool
    前端并不知道。**同一页面连续对话**时，下一轮 POST /api/chat 直接把内存里的
    messages 发过来，轨迹就丢了 —— 表现为「刷新页面后历史才生效」。

    只补协议消息，且严格挂在它所属的最终 assistant 之前：
      - 轨迹消息 id 形如 `<assistant_id>:tc:N` / `<assistant_id>:tool:<call_id>`，
        前缀就是那条最终 assistant 的 id；
      - incoming 里没有对应 assistant 时（如被中断、无最终回复的一轮）不补，
        避免产生孤儿 tool 消息；
      - incoming 已有同 id 消息（页面刷新过）不重复插入；
      - 该 assistant 被用户关掉「带入上下文」时，它的轨迹也不补。
    """
    if not incoming or not disk:
        return incoming
    ids_in = {str(m.get("id") or "")
              for m in incoming if isinstance(m, dict) and m.get("id")}
    groups: dict[str, list[dict]] = {}
    for m in disk:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        # 回合内引导也按「协议组」补回：它落在两轮工具轨迹之间，
        # 只补 assistant(tool_calls)/tool 而漏掉它，下一轮 steer 的位置就会
        # 漂到轨迹之前，与本轮模型所见不一致（前缀在分叉点后失效）。
        is_proto = (role == "tool"
                    or (role == "assistant" and m.get("tool_calls"))
                    or steer_mod.is_steer_message(m))
        # 记忆预检索块（id=mem:<digest>）也按「协议组」补回：锚点是它后面那条
        # 末条 user 的 id，下一轮必须回到锚点之前，与本轮模型所见位置一致。
        is_mem = isinstance(m.get("_memory_block"), dict)
        if not is_proto and not is_mem:
            continue
        mid = str(m.get("id") or "")
        if not mid or mid in ids_in:
            continue
        if is_mem:
            anchor = str((m.get("_memory_block") or {}).get("anchor") or "")
            groups.setdefault(anchor, []).append(m)
            continue
        owner = mid.split(":tc:")[0].split(":tool:")[0].split(":steer:")[0]
        if owner and owner != mid:
            groups.setdefault(owner, []).append(m)
    if not groups:
        return incoming
    out: list[dict] = []
    for m in incoming:
        if not isinstance(m, dict):
            out.append(m)
            continue
        owner = str(m.get("id") or "")
        pending = groups.get(owner)
        if pending:
            # 记忆块：锚点是 user 消息，插到锚点之前（与本轮模型所见一致）
            mems = [x for x in pending if isinstance(x.get("_memory_block"), dict)]
            if mems and m.get("role") == "user":
                out.extend(mems)
                groups[owner] = [x for x in pending
                                 if not isinstance(x.get("_memory_block"), dict)]
                if not groups[owner]:
                    del groups[owner]
        if (groups.get(owner) and m.get("role") == "assistant"
                and not m.get("tool_calls")
                and m.get("include_in_context") is not False):
            out.extend(groups[owner])
            del groups[owner]
        out.append(m)
    return out


# ----------------------- 配对修复（所有裁剪策略共用） -----------------------
def repair_tool_pairs(messages: list[dict]) -> list[dict]:
    """保证输出给模型的消息里 tool 消息与 tool_calls 严格配对。

    truncate / summary 按「条」丢中间段时可能切掉 assistant(tool_calls)
    却留下 role=tool（或反过来）。严格后端会直接 400，因此统一兜底：
      - 缺结果的调用：补一条固定占位 role=tool 消息；
      - 孤儿 tool 消息：转成 user 文本附注（保留信息，不冒充工具结果）。
    没有任何 tool 消息时是纯 no-op，对既有会话零影响。
    """
    has_tool = any(isinstance(m, dict) and
                   (m.get("role") == "tool" or m.get("tool_calls"))
                   for m in messages)
    if not has_tool:
        return messages
    out: list[dict] = []
    pending: list[str] = []
    dirty = False
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        if pending and m.get("role") != "tool":
            # 上一组调用的结果没跟上来：补齐占位，避免协议断裂
            for cid in pending:
                out.append({"role": "tool", "tool_call_id": cid,
                            "content": MISSING_RESULT})
                dirty = True
            pending = []
        if m.get("role") == "assistant" and m.get("tool_calls"):
            out.append(m)
            pending = [str(tc.get("id") or "")
                       for tc in (m.get("tool_calls") or [])
                       if isinstance(tc, dict)]
            continue
        if m.get("role") == "tool":
            cid = str(m.get("tool_call_id") or "")
            if cid and cid in pending:
                pending.remove(cid)
                out.append(m)
            else:
                # 孤儿结果：降级为普通文本，不再以 tool 角色发送
                out.append({"role": "user",
                            "content": "【历史工具输出（已脱离调用配对）】\n"
                                       + str(m.get("content") or "")})
                dirty = True
            continue
        out.append(m)
    for cid in pending:
        out.append({"role": "tool", "tool_call_id": cid,
                    "content": MISSING_RESULT})
        dirty = True
    # 未发生任何修复时原样返回（连列表对象都不复制），对既有会话零影响
    return out if dirty else messages
