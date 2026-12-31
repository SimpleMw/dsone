from __future__ import annotations

import html
import json
import re
from typing import Any

from .config import TOOLS_CONFIG
from .llm import UNFINISHED_ANSWER_PLACEHOLDER



# ---- 首轮强制工具调用（提示词的硬兜底）----
# 实测：bonsai-27b + disable_thinking + temperature 0.7 下，即使 system 里写死了
# 「执行类请求本轮第一个动作必须是工具调用」，模型仍会 finish_reason=stop
# 直接编出「已修改并验证」。llama.cpp 支持 tool_choice="required"（实测 HTTP 200
# 且返回 tool_calls），因此对本轮首轮 + 动作类意图强制至少调用一次工具，
# 之后各轮恢复 auto，不影响正常的「拿结果 → 写结论」流程。
_ACTION_RE = re.compile(
    r"(执行|运行|跑一下|跑一遍|测试|测一下|验证|复测|检查|查看|读取|读一下|打开|列出|"
    r"改成|修改|写入|写成|新建|创建|删除|安装|查一下|找一下|搜索|"
    r"文件内容|桌面|目录|路径|命令|脚本|环境|版本|状态)")




def _force_first_tool_call(prompt: str) -> bool:
    """仅当配置开启、且本轮需求命中「动作 / 本机对象」时才强制首轮调工具。"""
    if (TOOLS_CONFIG.get("bash") or {}).get("force_tool_call_on_action") is False:
        return False
    return bool(prompt) and bool(_ACTION_RE.search(prompt))

def _msg_field(msg: Any, name: str, default: Any = None) -> Any:
    """兼容 pydantic 对象 / dict 两种形态取字段。"""
    if isinstance(msg, dict):
        return msg.get(name, default)
    return getattr(msg, name, default)


# 文本形态 tool_call 的兜底解析（小模型不走 function calling 协议时会出现）。
# 纯字符串切片实现，不用正则——避免转义地狱，也更容易读。
# 实测背景：xxs-128k 多轮工具循环后（第 5 轮）退化成该文本格式，若不兜底，
# 原始标记会被当最终答案推给用户，"探测项目"这类任务看起来就是失败的。

# 标记常量用拼接写出（避免源码里出现完整 tool_call 字面量）
_TC_OPEN = "<" + "tool_call" + ">"
_TC_CLOSE = "</" + "tool_call" + ">"
_PM_OPEN = "<" + "parameter"
_PM_CLOSE = "</" + "parameter" + ">"

# Qwen 系还会把调用写成 <function_calls><invoke name=...>...</invoke>
# </function_calls>。旧实现只认 <tool_call>，这类纯工具调用文本会被当成
# 最终答案原样落盘（2026-11-21 会话实测 521 字符的收尾轮）。
_FC_OPEN = "<" + "function_calls" + ">"
_FC_CLOSE = "</" + "function_calls" + ">"
_IV_OPEN = "<" + "invoke"
_IV_CLOSE = "</" + "invoke" + ">"

# 剥离顺序：外层容器先整段丢掉，避免留下空壳标签。
_TEXT_TOOL_BLOCKS = ((_FC_OPEN, _FC_CLOSE),
                     (_TC_OPEN, _TC_CLOSE),
                     (_IV_OPEN, _IV_CLOSE))


def _has_text_tool_markers(content: str) -> bool:
    """正文里是否带文本形态的工具调用容器标记。

    只认两个完整容器开标记（`<tool_call>` / `<function_calls>`）：它们几乎不会
    出现在正常答案里。`<invoke` 前缀太短（`<invoke_something>` 之类也会命中），
    不参与半成品判定，只在 `_strip_text_tool_calls` 里按配对闭标记剥离。
    """
    return bool(content) and (
        _TC_OPEN in content or _FC_OPEN in content)


def _tag_attr(text: str, tag: str) -> str:
    """取 tag 属性里的名字（tag=xxx 或 tag name=xxx 两种写法），找不到返回 ""。"""
    s = text.find("<" + tag)
    if s < 0:
        return ""
    e = text.find(">", s)
    if e < 0:
        return ""
    head = text[s + len(tag) + 1:e].strip()
    if head.startswith("="):
        head = head[1:].strip()
    elif head.startswith("name="):
        head = head[len("name="):].strip()
    return head.strip('"').strip("'")


def _collect_text_parameters(body: str, args: dict) -> None:
    """把 <parameter=key>值</parameter> / <parameter name=key>值</parameter>
    收集进 args；值可能被模型做过 HTML 转义（&quot; / &amp;），反转义回原文。"""
    k = 0
    while True:
        ps = body.find(_PM_OPEN, k)
        if ps < 0:
            break
        pe = body.find(">", ps)
        if pe < 0:
            break
        ce = body.find(_PM_CLOSE, pe)
        if ce < 0:
            break
        key = _tag_attr(body[ps:pe + 1], "parameter")
        if key:
            args[key] = html.unescape(body[pe + 1:ce].strip())
        k = ce + len(_PM_CLOSE)


def _extract_text_tool_calls(content: str) -> list[dict]:
    """从文本输出中兜底解析工具调用（小模型不用 function calling 协议时）。

    兼容三类容器：
      * `<tool_call>...</tool_call>`：body 可为 JSON，或 `<function=name>` /
        `<function name=name>` 配 `<parameter=key>` / `<parameter name=key>`；
      * `<function_calls>` 包住的 `<invoke name=name>`，参数写在
        `<parameter name=key>值</parameter>` 里（Qwen 系常见）；
      * 单独出现的 `<invoke name=name>`。
    返回与结构化 tool_calls 同构的列表（arguments 为 JSON 字符串）。
    """
    out: list[dict] = []
    rest = content or ""
    n = 0
    # (开标记, 闭标记, 名字是否写在开标签上, 开标签 tag 名)
    blocks = ((_TC_OPEN, _TC_CLOSE, False, ""),
              (_IV_OPEN, _IV_CLOSE, True, "invoke"))
    for opener, closer, name_on_open, open_tag in blocks:
        pos = 0
        while True:
            s = rest.find(opener, pos)
            if s < 0:
                break
            gt = rest.find(">", s)
            if gt < 0:
                break
            e = rest.find(closer, gt)
            if e < 0:
                break
            body = rest[gt + 1:e].strip()
            pos = e + len(closer)
            name, args = "", {}
            if body.startswith("{"):
                try:
                    data = json.loads(body)
                    name = str(data.get("name") or "")
                    raw = data.get("arguments")
                    if isinstance(raw, dict):
                        args = raw
                    else:
                        # 延迟导入：agent_tools_exec 在模块级 import 本模块，
                        # 反向模块级 import 会成环；调用时两模块均已加载。
                        from .agent_tools_exec import _parse_arguments
                        args = _parse_arguments(raw)
                except (TypeError, ValueError):
                    name, args = "", {}
            if not name and name_on_open:
                name = _tag_attr(rest[s:gt + 1], open_tag)
            if not name:
                name = _tag_attr(body, "function")
            _collect_text_parameters(body, args)
            if name:
                out.append({"id": "call_text_%d" % n, "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False)})
                n += 1
    return out


def _strip_text_tool_calls(content: str) -> str:
    """清掉文本里的工具调用块，避免存入上下文后模型下一轮继续模仿该格式。

    未闭合的块（回答被 max_tokens 截断时常见）也一并丢弃：从第一个开标记
    起直到结尾都是半截计划，不是给用户的结论。旧实现只认 `<tool_call>`，
    两万多字符的 `<function=...>` 残片、以及 `<function_calls>` 纯调用文本
    都会整段留在答案里。
    """
    raw = content or ""
    if not raw:
        return ""
    if not _has_text_tool_markers(raw):
        # 单独出现的 <invoke ...>...</invoke>（没有外层容器）仍要剥，但要求
        # 闭标记配对：孤立的 "<invoke" 可能只是普通文本，不能整段丢弃。
        if not (_IV_OPEN in raw and _IV_CLOSE in raw):
            return raw
    stripped = raw
    for opener, closer in _TEXT_TOOL_BLOCKS:
        if opener == _IV_OPEN and closer not in stripped:
            continue
        parts: list[str] = []
        rest = stripped
        while True:
            s = rest.find(opener)
            if s < 0:
                parts.append(rest)
                break
            parts.append(rest[:s])
            e = rest.find(closer, s)
            if e < 0:
                # 未闭合：开标记可能是被截断的工具调用，也可能是正文里引用的
                # 标记。真实调用容器内必带 <parameter>/<invoke> 结构；没有则
                # 视为引用，保留原文（2026-11-26 09:33 事故：正文中未闭合的
                # <tool_call> 引用导致完整答案被截掉后半段）。
                tail = rest[s:]
                if opener == _IV_OPEN or _PM_OPEN in tail or _IV_OPEN in tail:
                    break  # 截断的调用：rest[:s] 已收好，后面整段丢弃
                parts.append(tail)
                break  # 视为引用：标记及之后原文保留
            rest = rest[e + len(closer):]
        stripped = "".join(parts).strip()
    if stripped:
        return stripped
    # 剥成空串：只有原文本身以工具调用块开头（纯调用文本 / 被截断的半截
    # 调用）时才允许为空。否则说明标记只是正文里的引用（如讨论 agent 协议
    # 时提到 <tool_call> 字样），回退原文——完整答案绝不该被剥没
    # （2026-11-26 09:33 会话：806 字纯文本答案被剥成空串 → 落盘占位符）。
    first = min((raw.find(o) for o in (_FC_OPEN, _TC_OPEN, _IV_OPEN)
                 if raw.find(o) >= 0), default=-1)
    return "" if first == 0 else raw



def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _reasoning_overlap_ratio(content: str, reasoning: str,
                             seed: int = 40, step: int = 100,
                             max_seeds: int = 200) -> float:
    """正文里等间隔取短片段，统计有多少能在 reasoning 里找到。

    比公共前缀更宽：既覆盖「整段思考复述进正文」，也覆盖「thinking 通道
    中途切到 content、模型继续写草稿」——后者正文是思考的续写，公共前缀
    为 0，但正文里反复出现与思考相同的计划 / 代码段落。2026-11-21 会话
    实测：26266 字符思考草稿命中 81.7%，同一会话的正常答案命中 0%。

    短片段（40 字符）对块边界偏移不敏感；均匀采样封顶，避免超长正文
    对 reasoning 做 O(n*m) 级别扫描。
    """
    if not content or not reasoning:
        return 0.0
    n = (len(content) - seed) // step + 1
    if n <= 0:
        return 0.0
    stride = max(1, n // max_seeds)
    hit = total = 0
    for i in range(0, n, stride):
        total += 1
        if content[i * step:i * step + seed] in reasoning:
            hit += 1
    return hit / total if total else 0.0


# thinking 通道被预算切断时，模型会把思考的尾部（甚至整段）写进 content：
# 开标签留在 reasoning 里、闭合标签落到 content 里，是这类残片最硬的证据。
_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"
_THINK_MIN_LEN = 2000
_FRAGMENT_HEADS = set(")]}`.,;:") | {'"', "'"}


def _has_think_fragment(content: str) -> bool:
    """正文里是否混入 <think> / </think> 残片。

    只对超长正文启用：短答案里引用标签（例如解释模型行为）不该被误判。
    """
    return bool(content) and len(content) >= _THINK_MIN_LEN and (
        _THINK_OPEN in content or _THINK_CLOSE in content)


def _looks_like_continuation(content: str, reasoning: str) -> bool:
    """正文是否像「从本轮 reasoning 半截处接上」的续写残片。

    thinking 预算耗尽后模型会在 content 通道继续写草稿；后半段是「新写的」，
    与本轮 reasoning 的片段重合率可能为 0（2026-11-21 13:11 实测 0.089），
    但正文开头必然是引号 / 括号 / 小写字母这类接不上的残片：
      reasoning 末尾 `row.appendChild(el("span", "sess`
      content 开头  `", ...));`
    """
    if not content or not reasoning:
        return False
    head = content.lstrip()[:1]
    if not head:
        return False
    if head in _FRAGMENT_HEADS:
        return True
    tail = reasoning.rstrip()[-1:]
    if tail and tail not in "。！？.!?\n" and (head.islower() or head in "(*+-"):
        return True
    return False


def _is_unfinished_answer(content: str, reasoning: str, *,
                          finish_reason: str = "",
                          reasoning_all: str = "") -> bool:
    """判断本轮正文是不是「半成品」，不该被当成完整结论写进 context.json。

    命中任一强特征即判定：
      * 占位本身（上一路径已把只有思考的情况换成了占位）；
      * 正文里还有文本工具调用标记（`<tool_call>` / `<function_calls>` /
        `<invoke ...>`）—— 模型仍在写调用计划而非结论，收尾轮尤其常见；
      * 超长正文混入 `<think>` / `</think>` 残片 —— thinking 通道被切断；
      * 正文与 reasoning_content 有很长的公共前缀 —— 整段思考复述进正文；
      * 正文超长且与（跨轮累积的）思考片段重合率 ≥60% —— 复述前几轮思考；
      * `length` + 本轮有思考 + 正文是续写残片 —— 思考被切断后在 content
        里继续写新草稿（2026-11-21 13:11 实测 24437 字符、重合率仅 0.089）。

    刻意**不**把单纯的 finish_reason=length 算进来：一篇正常长答案被截断时，
    已写出的部分仍要留在上下文里，否则用户发「继续」模型无从接起。
    """
    if not content:
        return False
    if content == UNFINISHED_ANSWER_PLACEHOLDER:
        return True
    if _has_text_tool_markers(content):
        return True
    if _has_think_fragment(content):
        return True
    # 复述的是前几轮思考时，本轮 reasoning 里找不到；改用跨轮累积文本。
    ref = reasoning_all or reasoning
    if reasoning:
        n = _common_prefix_len(content, reasoning)
        if n >= 500 and n >= len(content) * 0.7:
            return True
        # 只对明显超长的正文启用：正常长答案（哪怕贴了代码片段）几乎不可能
        # 让 60% 以上的等间隔片段都落在自己的思考文本里，实测命中率为 0%。
        if (len(content) >= 2000
                and _reasoning_overlap_ratio(content, ref) >= 0.6):
            return True
        # 最后一层只认明确组合，不把「length」单独当半成品。
        if (finish_reason == "length" and len(content) >= 2000
                and _looks_like_continuation(content, reasoning)):
            return True
    return False

