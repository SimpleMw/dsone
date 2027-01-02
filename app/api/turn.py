"""在途回合子系统：回合注册表 + 生成循环 worker（run_turn）+ 上下文压缩事件落盘。

2026-11-28 从 app/server.py 抽出（结构改造 B1）：回合与 SSE 连接解耦的核心逻辑
独立成模块；server.py 只做路由分发并 re-export 本模块名称保持兼容。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime

from ..config import CONTEXT_CONFIG, DEFAULT_CONFIG, NOTIFY_CONFIG, TOOLS_CONFIG, active_config_path, get_cache_profile_config, get_cli_config, get_mcp_config, get_permissions_config, get_prompts_config, get_skills_config, get_voice_config, save_permissions_config, save_tools_config
from ..llm import UNFINISHED_ANSWER_PLACEHOLDER, call_llm, content_text, sanitize_messages, stream_llm
from ..context_manager import append_runtime_context, apply_context_strategy, compute_identity
from ..tools import bash_tool_schema, code_tool_schema, describe_cli_registry, describe_shell_env, memory_tool_schema, orchestrate_tool_schema, run_tasks_tool_schema, schedule_task_tool_schema, search_history_tool_schema, webfetch_tool_schema, websearch_tool_schema
from .. import cache_profile, event_bus, llm_log, mcp as mcp_client, notify, permissions as perms, skills as skills_mod, steering as steer_mod, tool_history as tool_hist
from ..workspace import load_workspace_settings, save_agent_history, save_context, save_workspace_settings
from ..agent_loop import run_agent_loop
from ..agent_loop import TASK_MAX_CONTINUE
from .. import memory_prefetch as _mp
from ..tools import _TOOL_ORDER, session_tool_schema
from .. import diag  # noqa: E402  诊断日志（吞异常留痕）

# 语音模式（豆包式）L3 提示词：简短口语化、不输出代码/表格
VOICE_MODE_PROMPT = (
    "【语音模式】用户正在语音对话，请遵守：\n"
    "1. 用简短口语化的中文回答，每次 1~3 句话，避免长段落、列表和分点；\n"
    "2. 不要输出代码块、表格或 Markdown 格式；\n"
    "3. 需要查证时直接调用工具，工具返回后用一句话简述结果；\n"
    "4. 问题不适合语音（如需大段代码或详细文档）时，简短说明并提示用户切回文字模式；\n"
    "5. 用户消息来自语音识别，可能存在同音错别字：先结合对话上下文自行纠正理解，"
    "不要照错字字面执行；纠正后含义有重大歧义时，用一句话向用户确认。"
)

# 语音来源提示（⚡ 自动发送路径专用）：该路径不降级 Agent 模式（无 voice_mode），
# 只补一条同音纠错指引——SenseVoice 对同音不同义的字/词偶发错识，
# 让模型结合上下文自行纠正，而不是照错字字面执行。
VOICE_ASR_NOTE = (
    "【语音输入】本条用户消息来自语音识别，可能存在同音错别字："
    "请结合对话上下文自行纠正理解，不要照错字字面执行；"
    "纠正后含义有重大歧义时，先用一句话向用户确认。"
)

# 进行中的对话请求登记表：request_id -> threading.Event
# 前端点“停止”时调用 /api/cancel 设置对应 Event，后端生成循环据此立即中断
_active_requests: dict[str, threading.Event] = {}
# 任务分解执行时，单个请求内“正在跑”的并行批次任务登记表：
#   request_id -> {task_index -> threading.Event}
# 前端可带 task_index 调 /api/cancel，只中断该并行批次里的某一条任务，
# 其余并行任务不受影响；不带 task_index 则中断整个请求。
_task_stop_registry: dict[str, dict[int, threading.Event]] = {}
# 同一会话的对话互斥兜底：session_folder -> {"req_id", "at"}。
# 前端已拦截在途发送，这里挡住多标签页 / 直接调 API 的并发写入 ——
# 两个 /api/chat 同时基于同一份历史生成、各自 finally 落盘，会让 user 消息
# 与工具轨迹交错、前缀缓存分叉。不同会话、run_tasks 单请求内的并行子任务不受影响。
_session_chat_active: dict[str, dict] = {}
_active_lock = threading.Lock()

# 回合内引导邮箱：req_id -> SteeringMailbox，与 _active_requests 同生命周期。
# 独立于 tools / prompts，纯服务端内部控制，不进 L0 / L3 / tools schema，
# 因此开关变化不影响 compute_identity 与任何历史会话的 KV 前缀。
_steer_registry = steer_mod.SteeringRegistry()

# ---- 在途回合注册表（2026-11-25）：回合与 SSE 连接解耦 ----
# _active_turns: session_key -> 回合 dict。生成循环在独立 worker 线程
# （_run_turn）里跑；SSE 连接只是"观看者"（_stream_turn 回放+跟随）。
# 页面刷新 / 关闭浏览器不再中断回合，唯一停止入口是 /api/cancel。
_turn_lock = threading.Lock()
_active_turns: dict[str, dict] = {}
_TURN_MAX_SECONDS = 1800     # 在途回合看门狗：超过 30 分钟强制停止
_APPROVAL_STALL_SECONDS = 30  # 审批宽限：有观看者但挂起超过此时长仍无人
                              # 处理，就无条件补推飞书（防手机熄屏/浏览器
                              # 挂起时 SSE 连接半开、viewers 假活吞掉通知）
_TURN_MAX_EVENTS = 4096      # 事件缓冲上限（超出丢最旧；只影响回放完整性）

def ensure_stable_system(messages: list) -> list:
    """L0 固定前缀：保证有一条 system，但**绝不改写历史里已有的 system**。

    旧实现把项目级设定 / 挂载文件清单原地追加进 messages 的 system content，
    而存盘用的正是同一批 dict —— 下一轮历史里的 system 已经带上这段内容，
    于是又被追加一次，system 每轮变长、前缀每轮归零。现在动态信息一律走
    L3（append_runtime_context）——冻结在 system 末尾，但只改浅拷贝、不写回
    存盘历史，所以不会累加。这里只在完全没有 system 时补一条代码默认。
    """
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "system":
            return messages
    return [{"role": "system",
             "content": get_prompts_config()["system_prompt"]}] + list(messages)


# ----------------------- 冻结摘要状态（按会话目录持久化） -----------------------
def _summary_state_path(folder: str) -> str:
    return os.path.join(folder, "context-summary.json")


def load_summary_state(folder: str) -> dict:
    """读取本会话的冻结摘要分叉状态；不存在/损坏时返回空 dict。

    注意：新会话首轮必然没有 context-summary.json，FileNotFoundError 是
    正常路径，静默返回空 dict，不打 traceback（旧实现对每轮新会话都刷
    一条误导性 WARNING「解析请求体失败」）。只有 JSON 损坏等真异常才留痕。
    """
    try:
        with open(_summary_state_path(folder), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        diag.warn_exc("turn", "读取冻结摘要状态失败", e)
        return {}


def save_summary_state(folder: str, state: dict) -> None:
    """原子写入冻结摘要状态（失败不影响对话，下一轮最多重新生成一次摘要）。"""
    try:
        os.makedirs(folder, exist_ok=True)
        path = _summary_state_path(folder)
        tmp = path + ".tmp"
        payload = dict(state or {})
        payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        diag.warn_exc("turn", "原子写文件失败", e)


def discard_summary_state(folder: str) -> None:
    """会话归档 / 清空时丢弃旧分叉点，避免摘要串到新对话。"""
    try:
        os.remove(_summary_state_path(folder))
    except OSError:
        pass


def _current_profile(api_base: str = "", model_id: str = "") -> dict:
    """取当前后端能力档案（带进程内 TTL 缓存 + config.json 显式覆盖）。"""
    base = api_base or DEFAULT_CONFIG.get("api_base") or ""
    mid = model_id or DEFAULT_CONFIG.get("model_id") or ""
    return cache_profile.detect_profile(base, mid, get_cache_profile_config())


def _runtime_header() -> str:
    return ("【本轮运行时信息】\n（以下为系统级运行说明，请与系统提示同等遵守；"
            "它们固定冻结在 system 末尾，位置不随轮次移动，只有内容真正变化时才会"
            "损失一次前缀缓存命中）")


def _as_pos_int(v) -> int | None:
    """前端预算字段 → 正整数；空 / 非法 / ≤0 一律视为未设置（None）。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _budget_from_payload(payload: dict) -> tuple[int | None, int | None]:
    """前端双预算 → (max_tokens, reasoning_budget)。

    映射规则（留空 = 不发送，模型自适应）：
        思考 T + 正文 B → max_tokens=T+B, reasoning_budget=T
        仅思考 T        → 只发 reasoning_budget=T
        仅正文 B        → 只发 max_tokens=B
        均留空          → 都不发（thinking 预算回落 config 默认）

    兼容旧版前端 / 直接调 API 的 max_tokens（总预算）：新字段缺省时
    原样透传，思考预算回落 config 默认，行为与改造前一致。
    """
    t = _as_pos_int(payload.get("thinking_budget"))
    b = _as_pos_int(payload.get("content_budget"))
    if t is None and b is None:
        raw = payload.get("max_tokens")
        return (_as_pos_int(raw), None)
    if t is not None and b is not None:
        return t + b, t
    if t is not None:
        return None, t
    return b, None


# ---------- 上下文压缩事件（纯展示旁路：不进 messages / 不回喂模型） ----------
def build_context_event(info: dict) -> dict | None:
    """把本轮 ctx_info 归一成一条「压缩确实发生过」的事件，否则返回 None。

    事件只经 SSE `context.context_event` 旁路推给前端，并落到
    agent-history.json（sidecar）；绝不能写进 context.json 的消息序列，
    否则会改坏 KV 前缀缓存的共同分母。

    触发条件（任一）：
      - summarized:         summary 策略新建了冻结摘要分叉
      - fallback:           摘要失败，兜底改走 truncate
      - guard:              后端窗口硬上限保护，强制裁剪
      - dropped_turns > 0:  truncate 策略实际丢掉了中间历史
    未压缩的轮次返回 None：既不推送也不落盘，避免刷屏。
    """
    if not info:
        return None
    base = {
        # key 只用于落盘去重：一轮内多次写同一消息、或并行子任务同秒压缩时，
        # 靠它区分不同事件（time 只有秒级精度，不能单独作为判重依据）。
        "key": uuid.uuid4().hex[:10],
        "time": datetime.now().isoformat(timespec="seconds"),
        "strategy": info.get("strategy") or "",
        "history_tokens": info.get("history_tokens", 0),
        "managed_tokens": info.get("managed_tokens", 0),
        "note": info.get("note") or "",
    }
    if info.get("summarized"):
        return {**base, "kind": "summary",
                "compressed_turns": info.get("compressed_turns", 0),
                "fork_index": info.get("fork_index", 0),
                "segments": info.get("segments", 0),
                "summary_tokens": info.get("summary_tokens", 0)}
    if info.get("fallback"):
        return {**base, "kind": "fallback_truncate",
                "note": "摘要失败，兜底改用固定裁剪",
                "fallback_reason": info.get("fallback_reason", ""),
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    if info.get("guard"):
        return {**base, "kind": "guard_truncate",
                "note": "后端窗口硬上限保护，强制裁剪",
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    if info.get("dropped_turns"):
        return {**base, "kind": "truncate",
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    return None


def _persist_context_event(folder: str, message_id: str, event: dict,
                           *, task_index: int | None = None) -> None:
    """把一条压缩事件挂在指定消息 id 下（落盘 agent-history.json）。

    message_id 必须是前端那条 assistant 消息的 id：
      - 主 chat：后端生成的 assistant_id（SSE `assistant_id` 事件下发）；
      - /api/tasks：task_start 下发的 msg_id（前端已用它作子任务消息 id）。
    `context` 单值兼容旧回放；`context_events` 列表供一轮多次压缩累加。
    """
    if not folder or not message_id or not event:
        return
    ev = dict(event)
    if task_index is not None:
        ev["task_index"] = task_index
    save_agent_history(folder, message_id,
                       {"context": ev, "context_events": [ev]})

def _session_url(ws: str, session_id: str) -> str:
    """飞书「打开会话」按钮的直达链接：base_url/?ws=<工作空间>&sid=<会话id>。
    前端 initApp 解析这两个 query 参数自动选中对应会话。"""
    sub = (NOTIFY_CONFIG or {}).get("feishu") or {}
    base = str(sub.get("base_url") or "").rstrip("/")
    if not base or not session_id:
        return ""
    from urllib.parse import quote
    return (f"{base}/?ws={quote(ws, safe='/:')}"
            f"&sid={quote(session_id, safe='')}")

def run_turn(h: "Handler", turn: dict) -> None:
    """在途回合 worker：生成循环与 SSE 连接解耦（2026-11-25）。

    由 _handle_chat 在独立线程里调用。所有 SSE 事件写进
    turn["events"] 缓冲；请求连接（或重连的 stream 连接）只是观看者，
    断开不影响本循环。stop_event 只由 /api/cancel 与看门狗置位。
    """
    payload = turn["payload"]
    pmeta, folder, smeta = turn["pmeta"], turn["folder"], turn["smeta"]
    meta = turn["meta"]
    cur_session = turn["cur_session"]
    messages = turn["messages"]
    config = turn["config"]
    model_label = turn["model_label"]
    request_prompt = turn["request_prompt"]
    project_prompt_extra = turn["project_prompt_extra"]
    req_id = turn["req_id"]
    stop_event = turn["stop_event"]
    assistant_id = turn["assistant_id"]
    steer_box = turn["steer_box"]
    task_stops = turn["task_stops"]
    session_key = turn["session_key"]
    watchdog = turn["watchdog"]
    assistant_parts: list[str] = []
    agent_meta: dict = {}

    # ---- 回合事件缓冲：生成循环与 SSE 连接解耦（2026-11-25）----
    # 所有事件先写 turn["events"]（seq 单调递增）；连接只是"观看者"：
    # 原请求连接经 _stream_turn 实时跟随，刷新后前端走
    # /api/chat/stream?request_id=&from_seq= 重连续看。页面刷新 /
    # 关闭浏览器不再中断回合（唯一停止入口 /api/cancel）。
    events = turn["events"]
    ev_lock = turn["ev_lock"]
    seq_counter = turn["seq"]
    # 事件写锁：Agent 并行执行工具时多个工具线程同时写事件，必须串行
    # 化 append（streamer 回放/跟随读取也共用这把锁）。
    chat_sse_lock = ev_lock

    def _sse_put(obj: dict) -> None:
        """事件写入核心：调用方必须已持有 ev_lock。

        threading.Lock 不可重入——持锁期间再调用会取锁的包装（sse /
        sse_guarded 的旧写法 with chat_sse_lock: sse(obj)）会永久死锁，
        整个回合 + 该会话的 status/stream 端点全部挂起（2026-11-26 修复）。
        """
        ev = dict(obj)
        ev["seq"] = seq_counter[0]
        events.append(ev)
        if len(events) > _TURN_MAX_EVENTS:
            del events[: len(events) - _TURN_MAX_EVENTS]
        turn["ev_cond"].notify_all()

    def sse(obj: dict) -> None:
        with ev_lock:
            seq_counter[0] += 1
            _sse_put(obj)

    # 先告知前端当前（可能刚新建的）工作空间 / 项目 / 会话信息
    sse({
        "type": "workspace",
        "project": (pmeta.get("id") if pmeta else meta.get("id")),
        "project_name": (pmeta.get("name") if pmeta else meta.get("name")),
        "project_path": (pmeta.get("path") if pmeta else folder),
        "session": (cur_session.get("id") if cur_session else None),
        "session_name": (cur_session.get("name") if cur_session else None),
        "path": (pmeta.get("path") if pmeta else folder),
        "name": (cur_session.get("name") if cur_session else meta.get("name")),
    })

    # 本轮 assistant 消息的稳定 id：由后端生成并立即告知前端，
    # 前端渲染助手消息时复用同一 id——这样 agent-history.json 里按
    # 消息 id 关联的思考/工具痕迹，刷新后能与 context.json 里的消息对上。
    # （id 已在请求登记处提前生成，引导消息要用它做 id 前缀。）
    sse({"type": "assistant_id", "id": assistant_id})

    # 包装 sse：done 事件先落盘 + event_bus 广播（锁外，避免持锁做
    # 磁盘 IO）。事件本身只写缓冲、不再因连接断开抛异常——回合的
    # 生死与任何观看者的离开无关。

    # 编排黑板快照只走 SSE 旁路：按 assistant_id 落盘一份供刷新回放
    # （goal 来自 orch_start，快照来自 orch_done；纯展示，不回喂模型）。
    orch_goal_holder = {"goal": ""}

    def sse_guarded(obj: dict) -> None:
        _ev_type = obj.get("type")
        if _ev_type == "orch_start":
            orch_goal_holder["goal"] = str(obj.get("goal") or "")
        elif _ev_type == "orch_done":
            try:
                save_agent_history(folder, assistant_id, {
                    "orchestration": {
                        "goal": orch_goal_holder["goal"],
                        "status": str(obj.get("status") or ""),
                        "waves": int(obj.get("waves") or 0),
                        "summary": str(obj.get("summary") or ""),
                        "bb_path": str(obj.get("bb_path") or ""),
                        "blackboard": obj.get("blackboard") or {},
                        "events": list(obj.get("events") or [])[-200:],
                    },
                })
            except Exception as e:  # noqa: BLE001
                diag.warn_exc("turn", "回放数据落盘失败", e)
        if _ev_type == "done":
            # 结束状态落盘：truncated / finish_reason 以前只走 SSE 事件，
            # 刷新回放时 end_reason 仍是 completed，复盘查不出哪一轮被
            # max_tokens 截断、哪一轮只吐了半成品。写进 agent-history.json
            # 的 completion 段（纯展示旁路，绝不回喂模型）。
            # 放在 chat_sse_lock 之外，避免持 SSE 锁做磁盘 IO。
            save_agent_history(folder, assistant_id, {
                "completion": {
                    "truncated": bool(obj.get("truncated")),
                    "unfinished": bool(obj.get("unfinished")),
                    "finish_reason": str(
                        obj.get("finish_reason")
                        or ("length" if obj.get("truncated") else "stop")),
                    "continue_rounds": int(obj.get("continue_rounds") or 0),
                    # 结束细分：completed 里的 answer / answer_empty /
                    # model_error / stopped（普通 chat 路径为空串）
                    "detail": str(obj.get("detail") or ""),
                },
            })
            # 会话级总线：多浏览器 / 多设备实时收到「回合完成」
            try:
                event_bus.publish(
                    str(cur_session.get("id") or ""),
                    {"type": "chat_done",
                     "session": cur_session.get("id"),
                     "session_name": cur_session.get("name") or "",
                     "assistant_id": assistant_id})
                notify.notify_chat_done(
                    str(cur_session.get("name") or "未命名会话"),
                    "".join(assistant_parts),
                    session_url=_session_url(str(pmeta.get("path") if pmeta else folder),
                                            str(cur_session.get("id") or "")))
            except Exception as e:  # noqa: BLE001
                diag.warn_exc("turn", "推送旁路失败", e)
        with chat_sse_lock:
            seq_counter[0] += 1
            _sse_put(obj)

    # Agent 痕迹收集：思考文本 + 工具轨迹实时写入 agent-history.json
    reasoning_buf: list[str] = []
    tool_trace: list[dict] = []
    # 按轮分组的展示痕迹。rounds_buf 里 tools 存的是与 tool_trace 相同的
    # dict 引用：tool_result 回填 stdout / ok 时两处一起变，不用二次同步。
    # 它只进 agent-history.json（纯展示旁路），不进 context.json / 不回喂模型。
    rounds_buf: dict[int, dict] = {}

    def _round_of(obj: dict) -> int:
        try:
            return max(1, int(obj.get("round") or 1))
        except (TypeError, ValueError):
            return 1

    def _round_slot(r: int) -> dict:
        return rounds_buf.setdefault(
            r, {"round": r, "reasoning": "", "tools": []})

    def _rounds_snapshot() -> list[dict]:
        return [rounds_buf[k] for k in sorted(rounds_buf)]

    diff_trace: list[dict] = []   # 文件改动红绿 diff（刷新后按消息 id 回放）
    # run_tasks 拆分执行的子任务记录（子任务完成后由 agent_loop 追加）：
    # 最终把「用户指令 + 子任务回答」按同一批消息 id 落盘 context.json，
    # 与前端事后 persist 的内容按 id 合并去重，两边不会重复。
    split_records: list[dict] = []
    # 拆分调用序号计数器（单元素列表当可变引用用）：run_tasks / orchestrate
    # 每次派发前自增，本次产生的所有子任务记录共享同一个 seq。落盘时 seq 参与
    # 排序并写进消息的 _seq，前端回放据此把明细切块挂回各自轮次位置。
    split_seq = [0]
    # 本轮真实工具轨迹：agent_loop 按发生顺序回填标准的
    # assistant(tool_calls) / role=tool 消息，finally 里紧凑化后写回存盘历史，
    # 让下一轮模型能看见真实 stdout（而不是只看见上一段文字结论）。
    loop_trace: list[dict] = []
    # 先用服务端默认兜底（早期异常路径的 finally 也要用），
    # 后面拿到前端 context_config 后再合并覆盖。
    tool_hist_cfg = tool_hist.effective_config(CONTEXT_CONFIG)
    end_reason_holder: list[str] = [""]  # 闭包内可变，避免 nonlocal
    end_detail_holder: list[str] = [""]  # reason=completed 的细分（answer 等）
    end_logged: list[bool] = [False]     # agent_end 是否已记入对话日志（finally 兜底用）

    def record_tool(entry: dict) -> None:
        tool_trace.append(entry)
        save_agent_history(folder, assistant_id, {"tools": list(tool_trace)})

    def sse_agent(obj: dict) -> None:
        t = obj.get("type")
        if obj.get("task_index") is not None:
            # 子任务事件（run_tasks 拆分执行）：由 agent_loop.run_subtasks
            # 自行按子消息 id 落盘，父任务不记录——否则父消息的思考/工具
            # 痕迹会被子任务内容污染，刷新回放时重复展示。
            sse_guarded(obj)
            return
        if t in ("reasoning", "delta_retract"):
            # delta_retract 是流式工具轮被撤回进思考块的正文，与 reasoning
            # 同样属于本轮思考；两者都按轮号落进 rounds[r].reasoning，
            # 否则刷新回放时这段会凭空消失、且无法与对应工具卡片对上。
            text = obj.get("content") or ""
            r = _round_of(obj)
            _round_slot(r)["reasoning"] += text
            reasoning_buf.append(text)
            save_agent_history(folder, assistant_id, {
                "reasoning_delta": text,   # 旧的单字段全量文本，兼容老前端
                "rounds": _rounds_snapshot(),
            })
        elif t == "tool_call":
            call_id = obj.get("call_id") or ""
            # 占位：等 tool_result 到达时补全结果字段
            # command_type = 模型在 tool_call 里声明的命令类型（可能为空）；
            # 回放时与 tool_result 里的实际 env / command_type 对照，能看出
            # 这条是模型指定的还是服务端自动识别的。
            tc_args = obj.get("arguments")
            if not isinstance(tc_args, dict):
                tc_args = {}
            # 与子任务共用构造函数：arguments / arguments_raw 必须真的落盘，
            # 否则历史占位符告诉模型「去 agent-history.json 读完整参数」
            # 是空头支票，模型被带偏后连查证都做不到。
            entry = tool_hist.tool_entry_from_event(obj)
            entry["declared_type"] = str(tc_args.get("command_type") or "")
            # run_code 的运行时 id（python / java…）：纯展示字段，
            # 回放时工具卡片标题直接显示它，不回喂模型。
            entry["runtime"] = str(tc_args.get("runtime") or "")
            # 归属轮次：前端按它把这张卡片放进对应轮的分组容器。
            entry["round"] = _round_of(obj)
            _round_slot(entry["round"])["tools"].append(entry)
            tool_trace.append(entry)
            save_agent_history(folder, assistant_id, {
                "tools": list(tool_trace),
                "rounds": _rounds_snapshot(),
            })
        elif t == "tool_result":
            call_id = obj.get("call_id") or ""
            try:
                r = json.loads(obj.get("result") or "{}")
            except (TypeError, ValueError):
                r = {}
            for item in reversed(tool_trace):
                if item.get("call_id") == call_id:
                    item.update({
                        "ok": bool(obj.get("ok")),
                        "exit_code": r.get("exit_code"),
                        "stdout": r.get("stdout") or "",
                        "stderr": r.get("stderr") or "",
                        # 搜索 / 抓取类工具的失败原因在 error 里（stderr 为空），
                        # 不落盘的话刷新回放只剩「⚠️ 失败」四个字。
                        "error": r.get("error") or "",
                        "truncated": bool(r.get("truncated")),
                        "duration_ms": obj.get("duration_ms") or r.get("duration_ms") or 0,
                        # 本次实际执行环境 / 命令类型 / 失败改法：纯展示字段，
                        # 不回喂模型、不进 tools schema，回放时给人看。
                        "env": r.get("env") or "",
                        "command_type": r.get("command_type") or "",
                        "runtime": r.get("runtime") or item.get("runtime") or "",
                        "hint": r.get("hint") or "",
                    })
                    break
            save_agent_history(folder, assistant_id, {
                "tools": list(tool_trace),
                "rounds": _rounds_snapshot(),
            })
        elif t == "file_diff":
            # 独立的展示事件：只落痕迹供回放，不进 context.json / 不回喂模型
            # 每条 change 打上轮号，前端回放时按轮归位到对应思考块后面
            r = _round_of(obj)
            for ch in (obj.get("changes") or []):
                ch["round"] = r
                diff_trace.append(ch)
            save_agent_history(folder, assistant_id, {"diffs": list(diff_trace)})
        elif t == "agent_end":
            end_reason_holder[0] = obj.get("reason") or ""
            end_detail_holder[0] = str(obj.get("detail") or "")
            end_logged[0] = True
            # 对话日志：请求结束（面板据此把该请求标记为已完成/已停止）
            llm_log.log_event(sse_guarded, "agent_end", request_id=req_id,
                              reason=end_reason_holder[0],
                              detail=end_detail_holder[0])
            save_agent_history(folder, assistant_id, {
                "end_reason": end_reason_holder[0],
                "end_detail": end_detail_holder[0],
                "reasoning": "".join(reasoning_buf),
                "rounds": _rounds_snapshot(),
            })
        sse_guarded(obj)

    # ---- 分层上下文管线（L0 固定 system + 冻结 L3 / L1 append-only / L2 受控分叉）----
    # 优先使用前端在请求里带来的 context_config（配置面板实时调整），否则用服务端 CONTEXT_CONFIG。
    ctx_cfg = payload.get("context_config") or CONTEXT_CONFIG
    # 工具历史治理：服务端默认 + 前端面板覆盖（前端可能只传部分字段）
    tool_hist_cfg = tool_hist.effective_config(CONTEXT_CONFIG, ctx_cfg)
    # 发给模型前统一衰减旧工具结果（幂等：占位符逐 token 稳定）。
    # 前端收到 done 后会拿自己内存里的 messages 再 persist 一次，可能把
    # 磁盘上已衰减的旧结果覆盖回紧凑版，因此这里必须每轮都算一次 ——
    # 保证「真正发给模型」的形态不依赖磁盘当前存的是哪一种。
    if tool_hist_cfg["enabled"]:
        messages, _ = tool_hist.decay_old_tool_results(
            messages, cfg=tool_hist_cfg)

    # 当前工作空间根：技能目录与 settings.json 沙箱白名单共用，提前到此处算一次。
    ws_root = pmeta["path"] if pmeta else folder

    # ---- MCP / Skills：不主动灌进上下文（2026-11-15）----
    # 原则：每轮请求只放固定且必要的东西。MCP 工具一多，全量 schema 会吃掉
    # 上万 token；技能清单也随安装数量线性膨胀，还会让 system 前缀漂移。
    #   * 普通对话（use_tools=false）：不连 MCP、不扫技能目录；
    #   * Skills：清单不再进 system，模型用 load_skill（不传 name）按需取；
    #   * MCP：工具数 <= inline_limit 时仍可全量直挂，超过则只挂 1 个元工具；
    #   * 两者的使用指南都不再追加到 system，改由工具 description 承载。
    want_agent = bool(payload.get("use_tools"))
    # 语音模式（豆包式）：强制关思考 + 工具收窄到白名单 + 简短口语化提示
    voice_mode = bool(payload.get("voice_mode"))
    # 语音来源标记（⚡ 自动发送路径：前端只发 voice_from_voice，不带 voice_mode，
    # Agent 模式完整保留）：只注入同音纠错指引，不触发降级三件套。
    # 注意：不进 compute_identity 指纹——该标记逐轮可变，进指纹会让语音会话
    # 每轮 KV 全 miss；它只影响 L3 运行说明文本，与工具开关同级别处理。
    voice_from_voice = bool(payload.get("voice_from_voice"))
    # 思考模式开关（前端「模型配置」勾选框，随请求携带）：None = 未携带，
    # 沿用全局 config 的 disable_thinking；True/False = 本轮显式覆盖。
    # 注意：该值在 compute_identity 指纹内，开关切换会让历史会话下一轮 KV 全 miss 一次。
    _dth = payload.get("disable_thinking")
    disable_thinking_override = _dth if isinstance(_dth, bool) else None
    thinking_effective = (disable_thinking_override if disable_thinking_override is not None
                          else bool(DEFAULT_CONFIG.get("disable_thinking", True)))
    # 前端「本会话启用」逐工具状态：旧实现只把 use_mcp / use_skills 传过来，
    # 内置工具的开关根本没到服务端，所以关掉某工具后模型照样拿得到它的
    # schema 并调用 —— 卡片上的开关只是个装饰。缺省（旧前端 / 新工具）视为开。
    raw_tool_states = payload.get("tool_states")
    tool_states = raw_tool_states if isinstance(raw_tool_states, dict) else {}

    def _session_on(name: str) -> bool:
        return tool_states.get(name, True) is not False

    skills_cfg = get_skills_config()
    skills_include_global = skills_cfg.get("include_global", True) is not False
    use_skills = payload.get("use_skills", True) is not False
    # 双保险：服务端 skills.enabled + 前端本会话 use_skills（旧前端不带 = 视为开）。
    skills_on = bool(skills_cfg.get("enabled") and use_skills and want_agent)
    skills_all = (skills_mod.list_skills(ws_root, skills_include_global)
                  if skills_on else [])
    skills_active = [e for e in skills_all if e["enabled"]]
    skills_ctx = None
    if skills_on and skills_active:
        skills_ctx = {"ws_root": ws_root,
                      "include_global": skills_include_global,
                      "max_chars": skills_cfg.get("max_content_chars") or 20000}

    # MCP 工具发现提前到这里：identity 与工具装配都要用，只连一次（进程内缓存）。
    # 双保险：服务端 mcp.enabled + 前端本会话 use_mcp；普通对话不启动外部进程。
    use_mcp = payload.get("use_mcp", True) is not False
    mcp_schemas = mcp_client.get_schemas() if (use_mcp and want_agent) else []

    # 上下文模式：auto（少工具全挂 / 多工具按需发现）、discover（恒挂 1 个元工具）、
    # inline（旧行为，永远全量）。判定集中在 mcp.resolve_context_mode，自测可覆盖。
    mcp_mode, mcp_inline, mcp_discovery = mcp_client.resolve_context_mode(
        get_mcp_config(), len(mcp_schemas))

    # 后端能力档案 + 计算身份：换 api_base 时 auto 策略据此选 L2，
    # identity 变化则意味着本轮前缀必然失效（便于从日志解释命中率骤降）。
    # 工具名顺序属于身份：内置工具按 _TOOL_ORDER，MCP 工具按其稳定排序追加在末尾。
    prof = _current_profile(config.get("api_base", ""), config.get("model_id", ""))
    active_tool_names = [name for name in _TOOL_ORDER
                         if (TOOLS_CONFIG.get(name) or {}).get("enabled")
                         and _session_on(name)]
    if skills_ctx:
        active_tool_names.append("load_skill")   # 固定追加在内置工具末尾
    if mcp_schemas:
        if mcp_inline:
            active_tool_names += [(s.get("function") or {}).get("name") or ""
                                 for s in mcp_schemas]
        else:
            # 按需发现：真正挂在 tools= 里的只有这一个固定 schema
            active_tool_names.append(mcp_client.DISCOVERY_TOOL_NAME)
    if voice_mode:
        # 语音模式：工具收窄到 config voice.mode_tools 白名单（identity 同步收窄）
        _vt = set(get_voice_config().get("mode_tools") or [])
        active_tool_names = [n for n in active_tool_names if n in _vt]
    # 具体技能名不再参与身份：清单不进 system，安装 / 启停技能不再破坏前缀缓存。
    identity = compute_identity(
        model_id=model_label,
        api_base=config.get("api_base") or DEFAULT_CONFIG.get("api_base", ""),
        prompts=get_prompts_config(),
        tool_names=active_tool_names,
        disable_thinking=thinking_effective,
    )

    # 摘要函数：无条件构造但只在真正发生分叉时才调用（auto 可能解析成 summary，
    # 所以不能再按 ctx_cfg.strategy 提前判断）。冻结后绝大多数轮次不会走到这里。
    sum_prompt = (ctx_cfg.get("summary") or {}).get("summary_prompt", "")
    model_cfg = config or None

    def summarize_fn(old_msgs):  # noqa: E301
        formatted = "\n".join(
            f"[{m.get('role', '?')}] {content_text(m.get('content'))}"
            for m in old_msgs
        )
        user_content = (sum_prompt or "请简洁总结下面的对话记录。") + "\n\n" + formatted
        # 对话日志：摘要压缩本身也是一次模型调用（round=0 表示辅助调用）
        sum_call = llm_log.log_event(
            sse_guarded, "llm_call", request_id=req_id, round=0,
            model=model_label, params={"note": "上下文摘要分叉（内部调用，生成后冻结）"},
            messages=[{"role": "user", "content": user_content}])
        # 内部辅助调用：512 预算禁不起 thinking，强制关闭（不跟随全局开关）
        text = call_llm(
            [{"role": "user", "content": user_content}],
            config=model_cfg,
            temperature=0.2,
            max_tokens=512,
            force_disable_thinking=True,
        )
        llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                          round=0, round_id=sum_call.get("id") or "",
                          duration_ms=0, content=text or "",
                          finish_reason="stop",
                          extra={"note": "上下文摘要分叉（内部调用，生成后冻结）"})
        return text

    managed, ctx_info = apply_context_strategy(
        ensure_stable_system(messages),
        config=ctx_cfg,
        summarize_fn=summarize_fn,
        profile=prof,
        identity=identity,
        summary_state=load_summary_state(folder) if folder else {},
        save_summary_state=(lambda st: save_summary_state(folder, st)) if folder else None,
    )
    # runtime_blocks 是给 L3 用的内部文本，不下发前端；其余策略信息照常推送
    public_ctx = {k: v for k, v in ctx_info.items() if k != "runtime_blocks"}
    # 诊断：本轮真正生效的工具名（已按服务端总开关 + 本会话开关过滤），
    # 排查「开关不起作用」时可直接看这个值。
    public_ctx["tools_active"] = list(active_tool_names)
    # 诊断：本轮 MCP 实际注入了几个 schema（1 = 按需发现元工具）
    public_ctx["mcp_context"] = {
        "mode": mcp_mode, "tool_count": len(mcp_schemas),
        "injected": (len(mcp_schemas) if mcp_inline
                     else (1 if mcp_schemas else 0)),
        "discovery": mcp_discovery,
    }
    public_ctx["tool_history"] = {
        "enabled": tool_hist_cfg["enabled"],
        "max_result_chars": tool_hist_cfg["max_result_chars"],
        "keep_recent_rounds": tool_hist_cfg["keep_recent_rounds"],
        "history_rounds": len(tool_hist.tool_rounds(messages)),
    }
    # 压缩真发生时，实时提示条与落盘事件共用同一份数据：
    # SSE 旁路带 context_event（含发生时间/类型），agent-history.json 也存它，
    # 于是「对话框里看到的」和「以后回放看到的」逐字一致。
    ctx_event = build_context_event(public_ctx)
    ctx_payload = {"type": "context", **public_ctx}
    if ctx_event:
        ctx_payload["context_event"] = ctx_event
    sse_guarded(ctx_payload)
    llm_log.log_event(sse_guarded, "context", request_id=req_id, info=public_ctx)
    if ctx_event:
        # 挂在 assistant_id 下：前端回放按消息 id 取 trace 还原提示条
        _persist_context_event(folder, assistant_id, ctx_event)

    # ---- 执行：两种模式 ----
    # 1) Agent 模式：前端开关 use_tools 打开、且服务端 config.json 的
    #    tools.* 至少有一个启用（双保险，默认都关）时，走 ReAct
    #    工具调用循环（run_bash / run_tasks / websearch / webfetch …），系统提示词追加工具使用说明；
    # 2) 普通模式：直接流式对话（原逻辑）。
    # bash 的安全参数（超时 / 黑名单 / 白名单）一律以服务端配置为准，
    # 不接受前端覆盖，避免前端被注入后放宽约束。
    bash_cfg = dict(TOOLS_CONFIG.get("bash") or {})
    # schedule_task 的执行上下文：工作空间根 / 当前会话（缺省目标）/ 任务数上限
    bash_cfg["_schedule_ctx"] = {
        "ws_root": ws_root,
        "session": cur_session.get("id") or "",
        "session_name": cur_session.get("name") or "",
        "max_jobs": int((TOOLS_CONFIG.get("schedule_task") or {})
                        .get("max_jobs_per_workspace") or 20),
    }
    bash_cfg["_session_ctx"] = {
        "ws_root": ws_root,
        "session": cur_session.get("id") or "",
        "session_name": cur_session.get("name") or "",
    }
    # ---- Claude Code 风格文件权限：工作空间根 + 子树自动可写 ----
    # 旧实现把 cwd（会话目录）当成唯一隐式根，工作空间根及子目录反而不可写；
    # 且把命令里的只读引用也算成写目标，导致整条命令被连坐拒绝。
    # 判定统一交给 app/permissions.py，这里只把三层配置合并成本轮生效快照。
    # 下划线前缀 = 内部字段，不写回 config.json，也不进 tools schema。
    ws_settings = load_workspace_settings(ws_root)
    perm_cfg = get_permissions_config()
    ws_extra: list[str] = []
    for key in ("additionalDirectories", "allowed_roots"):
        ws_extra += [str(r) for r in (ws_settings.get(key) or []) if r]
    # 全局旧字段 tools.bash.allowed_roots 继续兼容：现有 config.json 无需改动
    legacy_roots = [str(r) for r in (bash_cfg.get("allowed_roots") or []) if r]
    merged_extra: list[str] = []
    for r in ws_extra + legacy_roots:
        if r and r not in merged_extra:
            merged_extra.append(r)
    perm_cfg["additionalDirectories"] = perms.dedupe_roots(
        list(perm_cfg.get("additionalDirectories") or []) + merged_extra)
    bash_cfg["_workspace_root"] = ws_root
    bash_cfg["_permissions"] = perm_cfg

    approval_timeout = int(perm_cfg.get("approval_timeout_seconds") or 60)

    def _approval_cb(payload: dict) -> dict:
        """推 SSE 等用户决定；「永久允许」按 ask_reasons 分类持久化。

        旧实现只认 violations 里的 outside 路径，于是「含不透明命令 javac」、
        「访问内网地址」这类审批点「永久允许」什么也没存，下次照样弹。
        现在四类各自记住对应对象，并且**同时 mutate 本轮快照**：
        perm_cfg / bash_cfg 是请求开始时复制的，光写盘要等下一次 /api/chat
        才生效，同一轮里的后续工具调用仍会重复弹窗。
        """
        def _dirs_of(paths: list) -> list[str]:
            out: list[str] = []
            for t in paths:
                p = str(t or "").strip()
                if not p:
                    continue
                d = p if os.path.isdir(p) else os.path.dirname(p)
                if d and d not in out:
                    out.append(d)
            return out

        def _persist_always(p: dict) -> str:
            reasons = [str(x) for x in (p.get("ask_reasons") or [])]
            # 兼容老 payload（没有分类字段）：按越界写处理。
            if not reasons and any(v.get("kind") == "outside"
                                   for v in (p.get("violations") or [])):
                reasons = ["outside"]
            remembered: list[str] = []

            # 1) 越界写目录 → 工作空间 settings.json
            if "outside" in reasons:
                targets = [v.get("path") for v in (p.get("violations") or [])
                           if v.get("kind") == "outside" and v.get("path")]
                roots, rejected = perms.sanitize_persist_roots(_dirs_of(targets))
                if rejected:
                    remembered.append("已拦截可疑目录（未保存）：" + "、".join(rejected[:3]))
                if roots:
                    cur = load_workspace_settings(ws_root)
                    saved = (list(cur.get("additionalDirectories") or [])
                             + list(cur.get("allowed_roots") or []))
                    for r in roots:
                        if r not in saved:
                            saved.append(r)
                    try:
                        save_workspace_settings(
                            ws_root, {"additionalDirectories": saved})
                        label = "已永久允许目录"
                    except Exception:      # noqa: BLE001  写盘失败仍本轮生效
                        label = "本轮已放行目录（写盘失败，未永久保存）"
                    perm_cfg["additionalDirectories"] = perms.dedupe_roots(
                        list(perm_cfg.get("additionalDirectories") or []) + roots)
                    remembered.append(label + " " + "、".join(roots[:3]))

            # 2) 不透明命令 → permissions.opaqueCommands.exempt（按首词记忆）
            if "opaque" in reasons:
                cmds = [str(x).strip() for x in (p.get("opaque_hits") or [])
                        if str(x).strip()]
                if cmds:
                    cur_opq = dict(perm_cfg.get("opaqueCommands") or {})
                    exempt = list(cur_opq.get("exempt") or [])
                    for c in cmds:
                        if c not in exempt:
                            exempt.append(c)
                    ok, err = save_permissions_config(
                        {"opaqueCommands": {"exempt": exempt}})
                    cur_opq["exempt"] = exempt
                    perm_cfg["opaqueCommands"] = cur_opq
                    remembered.append(
                        ("已永久允许命令 " if ok else "本轮已放行命令（保存失败：" +
                         str(err) + "）") + "、".join(cmds))

            # 3) 网络目标 → tools.bash.network_allow_hosts
            if "network" in reasons:
                hosts = [str(x).strip() for x in (p.get("network_hosts") or [])
                         if str(x).strip()]
                if not hosts:
                    hosts = [str(v.get("path")) for v in (p.get("violations") or [])
                             if v.get("kind") == "network" and v.get("path")]
                if hosts:
                    cur_hosts = [str(x) for x in (bash_cfg.get("network_allow_hosts") or [])]
                    for h in hosts:
                        if h not in cur_hosts:
                            cur_hosts.append(h)
                    ok, err = save_tools_config(
                        {"bash": {"network_allow_hosts": cur_hosts}})
                    bash_cfg["network_allow_hosts"] = cur_hosts
                    remembered.append(
                        ("已永久允许主机 " if ok else "本轮已放行主机（保存失败：" +
                         str(err) + "）") + "、".join(hosts[:3]))

            # 4) 只读越界 → permissions.filesystem.readRoots
            if "read_outside" in reasons:
                roots, rejected = perms.sanitize_persist_roots(
                    _dirs_of(list(p.get("out_of_scope_reads") or [])))
                if rejected:
                    remembered.append("已拦截可疑目录（未保存）：" + "、".join(rejected[:3]))
                if roots:
                    cur_fs = dict(perm_cfg.get("filesystem") or {})
                    rroots = list(cur_fs.get("readRoots") or [])
                    for r in roots:
                        if r not in rroots:
                            rroots.append(r)
                    ok, err = save_permissions_config(
                        {"filesystem": {"readRoots": rroots}})
                    cur_fs["readRoots"] = rroots
                    perm_cfg["filesystem"] = cur_fs
                    remembered.append(
                        ("已永久允许读取目录 " if ok else "本轮已放行读取（保存失败：" +
                         str(err) + "）") + "、".join(roots[:3]))

            return "；".join(remembered)

        # 飞书提醒把用户叫回来点审批；审批动作本身仍只能回会话页面做，
        # 超时按拒绝处理。
        # 旧实现只在「无前端观看者」时推，但手机熄屏恰恰相反：浏览器被
        # 系统挂起、SSE 连接半开仍算观看者，通知被屏蔽，用户看不到也点
        # 不了，审批被静默吞掉。现在：无观看者立即推（不重复推）；有
        # 观看者则等宽限（_APPROVAL_STALL_SECONDS），仍挂起就无条件补推
        # ——正在看页面的人会在宽限内点掉，不会被打扰。
        def _notify_stall() -> None:
            try:
                sid = str((cur_session or {}).get("id") or "")
                notify.notify_approval_required(
                    str((cur_session or {}).get("name") or "未命名会话"),
                    str(payload.get("command") or ""),
                    str(payload.get("reason") or ""),
                    session_url=_session_url(
                        str(pmeta.get("path") if pmeta else folder), sid),
                    timeout_seconds=approval_timeout)
            except Exception as e:  # noqa: BLE001
                diag.warn_exc("turn", "推送审批卡片失败", e)

        if not turn.get("viewers"):
            # 无观看者（浏览器关着/未打开）：立即推，不再重复推。
            _notify_stall()
            stall_after = 0
        else:
            # 有观看者但可能半开（手机熄屏/浏览器挂起）：宽限后补推。
            stall_after = _APPROVAL_STALL_SECONDS
        return perms.broker.request(
            payload, sse=sse_guarded, timeout=approval_timeout,
            on_allow_always=_persist_always,
            on_stall=_notify_stall,
            stall_after=stall_after,
            session_id=str((cur_session or {}).get("id") or ""))

    bash_cfg["_approval_cb"] = _approval_cb

    # 写边界只由 permissions.additionalDirectories 表达，allowed_roots 仍作
    # 旧字段兼容但不再被覆写成 diff 扫描根（一身二职容易配错）。
    # 红绿 diff 的扫描根走独立配置 tools.bash.diff_roots；未配置时
    # file_diff.resolve_roots 回落到旧 allowed_roots，保持向后兼容。
    diff_extra = [str(r) for r in (bash_cfg.get("diff_roots") or []) if r]
    bash_cfg["_diff_extra_roots"] = perms.dedupe_roots(diff_extra)
    # cwd=folder 是会话目录，用户真正改的文件多在工作空间根，两者都纳入。
    bash_cfg["_diff_roots"] = [ws_root, folder]
    rt_cfg = TOOLS_CONFIG.get("run_tasks") or {}
    ws_cfg = TOOLS_CONFIG.get("websearch") or {}
    wf_cfg = TOOLS_CONFIG.get("webfetch") or {}
    # 按服务端配置 + 固定顺序组装本轮可用工具（前端开关只决定是否走 agent 模式）
    # 内置三工具各产 1 个 schema；MCP 每台服务器可产 N 个，必须**展开追加**。
    # MCP 永远排在末尾，保证内置工具顺序不变（前缀缓存的计算身份）。
    schema_by_name = {
        "bash": bash_tool_schema,
        "code": code_tool_schema,
        "run_tasks": run_tasks_tool_schema,
        "orchestrate": orchestrate_tool_schema,
        "websearch": websearch_tool_schema,
        "webfetch": webfetch_tool_schema,
        "load_skill": skills_mod.load_skill_tool_schema,
        "search_history": search_history_tool_schema,
        "schedule_task": schedule_task_tool_schema,
        "memory": memory_tool_schema,
        "session": session_tool_schema,
    }
    code_cfg = TOOLS_CONFIG.get("code") or {}
    orch_cfg = TOOLS_CONFIG.get("orchestrate") or {}
    cfg_by_name = {"bash": bash_cfg, "code": code_cfg,
                   "run_tasks": rt_cfg, "orchestrate": orch_cfg, "websearch": ws_cfg,
                   "webfetch": wf_cfg,
                   "load_skill": {"enabled": bool(skills_ctx)},
                   "search_history": TOOLS_CONFIG.get("search_history") or {},
                   "schedule_task": TOOLS_CONFIG.get("schedule_task") or {},
                   "memory": TOOLS_CONFIG.get("memory") or {},
                   "session": {"enabled": True}}
    # 有效挂载 = 服务端 config.json 总开关 && 前端本会话开关。
    # 两层都开才把 schema 交给模型；顺序仍严格按 _TOOL_ORDER，
    # 不因开关变化而重排（compute_identity 的计算身份需要稳定）。
    effective_tools = {
        name: bool(cfg_by_name[name].get("enabled")) and _session_on(name)
        for name in _TOOL_ORDER
    }
    # 执行侧二次校验用：模型若从历史里照抄已关闭的工具名，agent_loop
    # 会在真正分发前拦掉，而不是「schema 没挂但仍能执行」。
    if voice_mode:
        _vt = set(get_voice_config().get("mode_tools") or [])
        effective_tools = {k: (v and k in _vt) for k, v in effective_tools.items()}
    bash_cfg["_tool_enabled"] = dict(effective_tools)
    agent_tools: list[dict] = [
        schema_by_name[name]() for name in _TOOL_ORDER
        if effective_tools[name]
    ]
    if mcp_schemas:
        # 工具多时只注入 1 个固定元工具，上下文不再随 MCP 接口数量增长
        agent_tools += (mcp_schemas if mcp_inline
                        else [mcp_client.discovery_tool_schema()])
    assistant_parts: list[str] = []
    agent_mode = bool(payload.get("use_tools") and agent_tools)
    # 双预算换算（思考 T + 正文 B → max_tokens=T+B / reasoning_budget=T；
    # 留空 = 不发送，模型自适应）。agent / 纯 chat 两条路径共用。
    chat_max_tokens, chat_reasoning_budget = _budget_from_payload(payload)

    # ---- L3 运行说明：冻结到 L0 system 末尾（位置固定，跨轮前缀逐位一致）----
    # 两个旧坑都要避开：① 追加进 system 且随 messages 一起落盘 → 下一轮又
    # 追加一次，system 每轮变长、前缀每轮全 miss；② 挂到最后一条 user 尾部 →
    # 下一轮该 user 变成历史时尾巴消失，相邻两轮在上一轮 user 中途分叉，同样
    # 每轮全 miss（会话 2026-11-08_15-53-43 实测每轮 0 命中）。
    # 现在只改浅拷贝、不写回存盘历史；内容不变时 system 逐 token 稳定，
    # 只有切工具开关 / 改挂载文件 / 新增排除声明才会损失一次命中。
    # ---- 环境段（先拼）----
    runtime_blocks = [str(b) for b in (ctx_info.get("runtime_blocks") or []) if b]
    if project_prompt_extra:
        runtime_blocks.append(str(project_prompt_extra).strip())
    # 会话引用说明（当前会话 id + 引用格式）：内容固定，不影响前缀缓存
    ref_block = str(turn.get("session_ref_block") or "").strip()
    if ref_block:
        runtime_blocks.append(ref_block)
    # 执行环境清单：平台 + 已登记运行时（属于环境，提前到能力之前）
    if agent_mode and (effective_tools.get("bash") or effective_tools.get("code")):
        runtime_blocks.append(describe_shell_env(
            bash_path=bash_cfg.get("bash_path"),
            powershell_path=bash_cfg.get("powershell_path"),
            python_path=bash_cfg.get("python_path"),
            runtimes=code_cfg.get("runtimes"),
            config_path=active_config_path()))
    # 外部 CLI 注册表（cli.items 非空才生成文本；与 shell 环境同段、同缓存策略）
    if agent_mode and effective_tools.get("bash"):
        cli_cfg = get_cli_config()
        if cli_cfg.get("enabled"):
            cli_text = describe_cli_registry(
                cli_cfg.get("items"), config_path=active_config_path())
            if cli_text:
                runtime_blocks.append(cli_text)

    # ---- 能力段（后拼）----
    if agent_mode:
        prompts = get_prompts_config()
        # 只注入内置工具指南。MCP / Skills 一律不进 system：
        # MCP 的用法写在 mcp_tools 元工具（或各工具 schema）的 description 里，
        # Skills 清单改由 load_skill 不传 name 时按需返回 —— 这样 system 前缀
        # 既不随 MCP 工具数量膨胀，也不随技能安装 / 启停而漂移。
        guide_keys = {"bash": "bash_tool_prompt",
                      "code": "code_tool_prompt",
                      "run_tasks": "run_tasks_prompt",
                      "orchestrate": "orchestrate_prompt",
                      "websearch": "websearch_tool_prompt",
                      "webfetch": "webfetch_tool_prompt",
                      "schedule_task": "schedule_task_prompt",
                      "memory": "memory_tool_prompt"}
        guide = "".join(str(prompts.get(guide_keys[n]) or "")
                        for n in _TOOL_ORDER
                        if n in guide_keys and effective_tools[n])
        if guide.strip():
            runtime_blocks.append(guide.strip())
    if voice_mode:
        runtime_blocks.append(VOICE_MODE_PROMPT)
    elif voice_from_voice:
        runtime_blocks.append(VOICE_ASR_NOTE)
    if runtime_blocks:
        managed = append_runtime_context(
            managed, "\n\n".join(runtime_blocks), title=_runtime_header())

    # ---- 记忆预检索（2026-11-28）：确定性触发，独立消息落盘注入 ----
    # 缓存纪律：块插在末条 user 之前（末条 user 保持纯净，KVMem 检索不受影响）；
    # digest 去重（历史已有同指纹块则不注入）；写盘后永不改写/重排。
    mem_block_msg = None
    if effective_tools.get("memory"):
        try:
            from .. import memory_prefetch as _mp
            mem_block_msg = _mp.build_memory_block(
                request_prompt, TOOLS_CONFIG.get("memory") or {}, managed)
            if mem_block_msg is not None:
                managed = _mp.inject_memory_block(managed, mem_block_msg)
        except Exception:
            mem_block_msg = None

    # 对话日志：请求开始（面板按 request_id 分组；mode 决定渲染风格）
    llm_log.log_event(
        sse_guarded, "request", request_id=req_id,
        mode="agent" if agent_mode else "chat",
        model=model_label,
        temperature=payload.get("temperature"),
        max_tokens=chat_max_tokens,
        reasoning_budget=chat_reasoning_budget,
        tools=[(t.get("function") or {}).get("name") or "" for t in agent_tools] if agent_mode else [],
        prompt=request_prompt,
        cache_profile=cache_profile.for_api(prof), identity=identity,
        strategy=public_ctx.get("strategy"),
        strategy_reason=public_ctx.get("strategy_reason"))
    try:
        if agent_mode:
            if steer_box is not None:
                _steer_registry.register(req_id, steer_box)
            # 动态信息已冻结在 L3（system 末尾），内容逐 token 稳定，不再二次注入
            agent_msgs = list(managed)
            agent_meta: dict = {}
            text = run_agent_loop(
                agent_msgs,
                config=config or None,
                temperature=payload.get("temperature"),
                max_tokens=chat_max_tokens,
                reasoning_budget=chat_reasoning_budget,
                stop_event=stop_event,
                sse=sse_agent,
                tools=agent_tools,
                bash_cfg=bash_cfg,
                skills_ctx=skills_ctx,   # load_skill 的工作空间/全局技能目录上下文
                mcp_discovery=mcp_discovery,  # 子任务同样只挂 1 个 MCP 元工具
                cwd=folder,  # 命令执行目录约束为当前工作空间
                max_rounds=bash_cfg.get("max_rounds") or 8,
                task_stops=task_stops,        # run_tasks 子任务停止信号登记表
                request_prompt=request_prompt,  # 原始需求（回显 + 子任务上下文裁剪）
                history_folder=folder,          # 子任务痕迹落盘目录
                split_records=split_records,    # 子任务消息落盘记录
                split_seq=split_seq,            # 拆分调用序号（回放定位明细位置）
                request_id=req_id,              # 随 tasks_plan 下发（单任务取消用）
                # 回填"最终答案是否仍被 max_tokens 截断 / 自动续写几轮"：
                # done 事件带 truncated（前端主气泡给可见提示；agent_end 事件也带）
                result_meta=agent_meta,
                trace_out=loop_trace,   # 本轮工具轨迹 → 写回存盘历史
                steering=steer_box,     # 回合内引导：轮边界 append 到 work 末尾
                force_disable_thinking=voice_mode,  # 语音模式强制关思考
                disable_thinking_override=disable_thinking_override,  # 前端思考开关
            )
            if text:
                assistant_parts.append(text)
            sse_guarded({"type": "done",
                         "truncated": bool(agent_meta.get("truncated")),
                         "unfinished": bool(agent_meta.get("unfinished")),
                         "finish_reason": str(agent_meta.get("finish_reason") or ""),
                         "continue_rounds": int(agent_meta.get("continue_rounds") or 0),
                         # 结束细分（answer / answer_empty / model_error /
                         # stopped）：与 agent_end 同源，落盘后复盘能区分
                         # 「真给出结论」与「出错 / 空收尾」
                         "detail": str(agent_meta.get("detail") or "")})
        else:
            # 对话日志：普通流式对话同样记录"实际发出的 messages"
            chat_started = time.monotonic()
            chat_call = llm_log.log_event(
                sse_guarded, "llm_call", request_id=req_id, round=1,
                model=model_label,
                params={"temperature": payload.get("temperature"),
                        "max_tokens": chat_max_tokens, "tools": [],
                        "reasoning_budget": chat_reasoning_budget},
                # 记录「真正发出去」的形态：出口 sanitize 会剥离内部字段并
                # 合并相邻同角色，日志与实际请求保持一致，便于排查前缀漂移
                messages=llm_log.safe_copy(sanitize_messages(managed)))
            gen = stream_llm(
                managed,
                config=config or None,
                temperature=payload.get("temperature"),
                max_tokens=chat_max_tokens,
                stop_event=stop_event,
                reasoning_budget=chat_reasoning_budget,
                force_disable_thinking=voice_mode,
                disable_thinking_override=disable_thinking_override,
            )
            finish_reason: str | None = None
            chat_cache = None
            try:
                for chunk in gen:
                    if isinstance(chunk, dict) and chunk.get("type") == "delta":
                        assistant_parts.append(chunk.get("content", ""))
                    elif isinstance(chunk, dict) and chunk.get("type") == "finish":
                        # 结束原因透传：length = 达到 max_tokens 上限、回答被截断
                        finish_reason = chunk.get("reason")
                    elif isinstance(chunk, dict) and chunk.get("type") == "usage":
                        # 收集本轮 KV 前缀缓存命中统计，随日志面板展示
                        chat_cache = (chunk.get("usage") or {}).get("cache") or chat_cache
                    sse_guarded(chunk)
                    if stop_event.is_set():
                        # 用户停止 / 看门狗超时：显式关流，触发
                        # stream_llm 的 finally 关闭底层 OpenAI 流。
                        try:
                            gen.close()
                        except Exception:
                            pass
                        break
                # 截断时在 done 事件带标记，前端据此提示用户“回复不完整，可发送继续续写”
                if stop_event.is_set():
                    llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                      round=1, round_id=chat_call.get("id") or "",
                                      duration_ms=(time.monotonic() - chat_started) * 1000,
                                      content="".join(assistant_parts),
                                      error="客户端断开")
                else:
                    sse_guarded({
                        "type": "done",
                        "truncated": finish_reason == "length",
                        "finish_reason": finish_reason or "",
                        # stream_llm 的「只有思考」兜底会推短占位，同样算半成品
                        "unfinished": ("".join(assistant_parts).strip()
                                       == UNFINISHED_ANSWER_PLACEHOLDER),
                        # 普通 chat 无 agent 循环的结束细分，留空串占位
                        "detail": "",
                    })
                    llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                      round=1, round_id=chat_call.get("id") or "",
                                      duration_ms=(time.monotonic() - chat_started) * 1000,
                                      content="".join(assistant_parts),
                                      finish_reason=finish_reason or "",
                                      cache=chat_cache)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 客户端主动断开（前端点“停止”/刷新页面）：显式关闭生成器，
                # 触发 stream_llm 的 finally 关闭底层 OpenAI 流，真正停止模型生成
                try:
                    gen.close()
                except Exception:
                    pass
                llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                  round=1, round_id=chat_call.get("id") or "",
                                  duration_ms=(time.monotonic() - chat_started) * 1000,
                                  content="".join(assistant_parts),
                                  error="客户端断开")
            except Exception as e:  # noqa: BLE001
                try:
                    sse_guarded({"type": "error", "message": str(e)})
                except Exception:
                    # 写错误事件时连接也已断开，忽略
                    pass
                llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                  round=1, round_id=chat_call.get("id") or "",
                                  duration_ms=(time.monotonic() - chat_started) * 1000,
                                  content="".join(assistant_parts), error=str(e))
                try:
                    gen.close()
                except Exception:
                    pass
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        # Agent 模式下客户端断开：直接吞掉（连接已不在，写什么都会失败）
        pass
    except Exception as e:  # noqa: BLE001
        try:
            sse_guarded({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        # 把本轮完整上下文（含本次 assistant 回复，可能被打断为片段）写回工作空间。
        # assistant 消息带后端生成的 id——与 agent-history.json 的键一致，
        # 前端渲染/刷新回放都靠这个 id 关联思考与工具痕迹。
        at = "".join(assistant_parts)
        full = list(messages)
        if mem_block_msg is not None:
            _mp.append_for_persist(full, mem_block_msg)
        # run_tasks 拆分执行的子任务消息。排序键 = (seq, group, index)：
        # seq 是本轮第几次拆分调用（agent_loop 派发时登记），必须排在最前——
        # 一轮里模型可能连续调两次 run_tasks（先跑第 1 批 → 中间还有别的回答 →
        # 再跑第 2 批），只按 (group, index) 排会把两批混在一起、且整块挤到
        # 本轮末尾，回放时明细就脱离了它所在的轮次（用户反馈的问题）。
        # 组内仍按 (group, index)：并行批次结束顺序不固定，排序保证
        # 「原始需求 → 各子任务 Q&A → 综合回答」的可读顺序。
        # 旧数据无 seq 时统一为 0，退化成原有单块行为。
        # id 与前端渲染/持久化用的同一批（task_start 下发的 msg_id/user_msg_id），
        # 前端随后 persist 时按 id 合并，不会重复。
        for rec in sorted(split_records,
                          key=lambda r: (r.get("seq", 0), r.get("group", 1),
                                         r.get("index", 0))):
            grp = rec.get("group", 1)
            full.append({
                "id": rec["user_msg_id"], "role": "user",
                "content": rec.get("instruction") or "",
                "include_in_context": True,
                "_group": grp,
                "_seq": rec.get("seq", 0),
            })
            full.append({
                "id": rec["msg_id"], "role": "assistant",
                "content": rec.get("content")
                or "（该子任务未产生内容，可能已被停止）",
                "include_in_context": True,
                "_group": grp,
                "_seq": rec.get("seq", 0),
                "_title": rec.get("title") or "",
            })
        # 本轮真实工具轨迹：标准 assistant(tool_calls) / role=tool 消息，
        # 紧凑化后带稳定 id 落盘。下一轮模型就能引用本轮 stdout，而不是
        # 只看见上一段（可能编造的）文字结论。子任务循环不导出轨迹。
        # 绝对路径统一成正斜杠：写进 JSON 不产生反斜杠转义，模型可直接
        # 复制 _history.file 去 run_bash 读取完整 stdout。
        history_file = os.path.join(folder, "agent-history.json").replace("\\", "/")
        trace_msgs = (tool_hist.compact_trace(
            loop_trace, assistant_id=assistant_id, cfg=tool_hist_cfg,
            history_file=history_file)
            if tool_hist_cfg["enabled"] else [])
        full.extend(trace_msgs)
        # 回合内引导落盘兜底：正常路径已由 compact_trace 按发生顺序写进
        # trace_msgs；tool_history.enabled=false 或异常路径时这里补齐，
        # 保证「模型看见的 == 磁盘里的」。同 id 在 _merge_messages 幂等去重。
        # 只落"已注入"的，排队未生效的一律不写盘，避免制造前缀分叉。
        if steer_box is not None and steer_box.applied:
            present_ids = {str(m.get("id") or "") for m in full
                           if isinstance(m, dict)}
            for rec in steer_box.applied:
                if str(rec.get("id") or "") not in present_ids:
                    full.append(dict(rec))
        if at or tool_trace or reasoning_buf or trace_msgs:
            # 有痕迹但无正文（如超轮收尾失败 / 被中断）时，也要落一条
            # 带 id 的 assistant 消息，否则痕迹将失去关联目标
            final_msg = {
                "id": assistant_id,
                "role": "assistant",
                "content": at or "（本轮未产生最终回复，详见思考与工具执行记录）",
                "include_in_context": True,
            }
            # 顺序修正提示：前端可能先于本 finally 把最终 assistant 写盘，
            # merge 会把新 id 的轨迹追加到它后面，导致 tool_calls / tool
            # 配对错位。声明「最终答案排在本轮最后一条轨迹之后」即可纠正，
            # 且不影响并发 merge 的去重语义（该字段不落盘）。
            if trace_msgs:
                final_msg["_insert_after"] = trace_msgs[-1]["id"]
            full.append(final_msg)
        # 落盘前的衰减窗口比入口多 1 轮：此时 full 里已追加了本轮轨迹，
        # 保持「落盘形态 == 本轮发给模型的历史形态」，不制造额外分叉。
        if tool_hist_cfg["enabled"] and tool_hist_cfg["keep_recent_rounds"] > 0:
            disk_cfg = dict(tool_hist_cfg)
            disk_cfg["keep_recent_rounds"] = tool_hist_cfg["keep_recent_rounds"] + 1
            full, _ = tool_hist.decay_old_tool_results(full, cfg=disk_cfg)
        try:
            save_context(folder, full)
        except Exception as e:
            diag.warn_exc("turn", "回合收尾落盘上下文失败（下一轮历史可能变短）", e)
        # 痕迹兜底：循环未正常结束（异常路径）时也写入已收集的部分
        if tool_trace or reasoning_buf:
            save_agent_history(folder, assistant_id, {
                "reasoning": "".join(reasoning_buf),
                "tools": tool_trace,
                "rounds": _rounds_snapshot(),
                "end_reason": end_reason_holder[0] or "stopped",
            })
        if not end_logged[0]:
            # agent 循环未发 agent_end（异常路径）：补一条结束日志，
            # 避免面板里该请求永远显示"执行中"
            llm_log.log_event(sse_guarded, "agent_end", request_id=req_id,
                              reason="completed", detail="")
        _steer_registry.unregister(req_id)
        with _active_lock:
            _active_requests.pop(req_id, None)
            _task_stop_registry.pop(req_id, None)
            # 只释放自己持有的那把锁：被后来者接管时不要误删新请求的登记
            if _session_chat_active.get(session_key, {}).get("req_id") == req_id:
                _session_chat_active.pop(session_key, None)
        # 回合收尾：注销注册表并唤醒所有 streamer（缓冲已写完，它们
        # 消费完剩余事件后自行退出）。放在落盘之后，保证前端收到
        # done 时磁盘上已是完整内容。
        watchdog.cancel()
        with _turn_lock:
            if _active_turns.get(session_key) is turn:
                _active_turns.pop(session_key, None)
        turn["done"] = True
        with turn["ev_cond"]:
            turn["ev_cond"].notify_all()
