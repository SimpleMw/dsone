"""
任务分解与执行：把复杂请求拆成多个子任务并按批次执行（plan-and-execute）。

与 context_manager 的「拆给大模型」是同一思路的延伸：
- context_manager 负责“历史太长时如何压缩 / 丢弃”再交给模型；
- tasks 负责“请求太复杂时如何拆成多步”再交给模型，并逐步累积上下文执行。

本模块只做第一步的“拆”：
- plan_tasks：让大模型把用户需求拆成结构化任务清单（JSON 数组）。

任务除了 title / instruction，还带一个 **group（执行批次）**：
    同一 group 的任务互不依赖、可以同时进行（并行）；
    不同 group 必须按序号从小到大先后执行（后一批依赖前一批的产出）。
这样前端就能把任务画成真正的流程图：串行是一条链，可并行是多分支再汇聚。

执行循环（逐任务应用上下文策略、流式调用、累积上下文、落盘）放在 app/server.py
的 /api/tasks 里，复用 apply_context_strategy 与 stream_llm，避免重复造轮子。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

# 规划阶段使用的系统提示词：要求模型只输出一个任务 JSON 数组
PLAN_SYSTEM_PROMPT = """你是一个任务规划助手。用户会给你一个复杂的请求（可能附带上下文对话）。
请把这个请求拆解为若干**可被依次或并行执行**的子任务，使得执行完这些子任务即可完整满足原始需求。

要求：
- 任务数量适中（通常 2~8 个），粒度合理，不要拆得过碎也不要过粗。
- 每个任务必须包含：
  - "title"：简短的中文标题（不超过 20 字）；
  - "instruction"：该步骤要执行的具体指令（面向执行模型，需自包含、清晰、可直接照做）；
  - "group"：**执行批次序号**，整数，从 1 开始递增。含义：
      · 相同 group 的任务 = 彼此没有依赖、可以同时进行的并行任务；
      · 不同 group = 必须按序号从小到大先后执行（后一批依赖前一批的产出）；
      · 如果所有步骤都必须严格依次执行，就给每个任务一个递增的不同 group（如 1、2、3…）。
- 如果原始需求本身已足够简单、无需拆分，则只返回 1 个任务（instruction 即原需求本身，group=1）。
- **只输出**一个 JSON 数组，不要任何额外解释、不要 Markdown 代码块围栏、不要前后缀。
  格式示例：
  [ {"title": "收集材料", "instruction": "...", "group": 1},
    {"title": "整理数据", "instruction": "...", "group": 1},
    {"title": "撰写报告", "instruction": "...", "group": 2} ]"""

# 单任务 JSON 中可能用到的“标题 / 指令”候选键（做字段归一化，兼容不同模型输出风格）
_TITLE_KEYS = ("title", "name", "任务", "步骤标题", "task", "step")
_INSTR_KEYS = ("instruction", "desc", "description", "内容", "具体指令", "步骤内容", "detail", "command")

# “执行批次 / 并行组”的候选键
_GROUP_KEYS = ("group", "parallel_group", "batch", "stage", "level", "phase", "批次", "阶段")
# “依赖”的候选键（部分模型会用 depends_on 而不是 group）
_DEP_KEYS = ("depends_on", "dependencies", "deps", "depend", "依赖", "前置任务", "依赖任务")


def _extract_json_array(text: str | None) -> list | None:
    """
    从模型返回文本中稳健地抽取第一个 JSON 数组。

    模型可能：
      - 直接返回数组；
      - 用 ```json ... ``` 代码块包裹；
      - 在数组前后加一些解释性文字。
    这里优先去围栏，再取第一个 '[' 到最后一个 ']' 之间的内容做 json.loads。
    """
    if not text:
        return None
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    s = t.find("[")
    e = t.rfind("]")
    if s != -1 and e != -1 and e > s:
        candidate = t[s : e + 1]
        try:
            data = json.loads(candidate)
        except Exception:
            return None
        if isinstance(data, list):
            return data
    return None


def _normalize_task(item: Any) -> dict | None:
    """把一个原始任务条目（可能是 dict / str）归一化为 {title, instruction}。"""
    if isinstance(item, str):
        item = {"instruction": item.strip()}
    if not isinstance(item, dict):
        return None
    title = ""
    for k in _TITLE_KEYS:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            title = v.strip()
            break
    instr = ""
    for k in _INSTR_KEYS:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            instr = v.strip()
            break
    if not instr and not title:
        return None
    if not title:
        title = instr[:20]
    if not instr:
        instr = title
    return {"title": title, "instruction": instr}


# ----------------------- 执行批次（group）解析 -----------------------

def _as_pos_int(v: Any) -> int | None:
    """把任意值转成正整数（支持 1 / "1" / "第2批" / "batch 3" 等写法）。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, int) and v > 0:
        return v
    if isinstance(v, float) and v > 0:
        return int(v)
    if isinstance(v, str):
        m = re.search(r"\d+", v)
        if m:
            n = int(m.group())
            return n if n > 0 else None
    return None


def _extract_group(item: dict) -> int | None:
    if not isinstance(item, dict):
        return None
    for k in _GROUP_KEYS:
        if k in item:
            n = _as_pos_int(item[k])
            if n is not None:
                return n
    return None


def _extract_deps(item: dict) -> list[str] | None:
    """取出依赖列表（原始形态）。返回 None 表示该条目没有提供依赖信息。"""
    if not isinstance(item, dict):
        return None
    for k in _DEP_KEYS:
        if k not in item:
            continue
        v = item[k]
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v]
        if isinstance(v, str):
            parts = [s for s in re.split(r"[,，、;；\s]+", v.strip()) if s]
            return parts if parts else []  # 空串视为“显式声明无依赖”
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return [str(int(v))]
    return None


def _levels_from_deps(dep_lists: list[list[str] | None], titles: list[str]) -> list[int] | None:
    """
    由 depends_on 推导执行层级（同一层 = 可并行）。
    依赖可以写成任务的自然序号（从 1 开始）或任务标题。
    解析失败或存在环时返回 None，由调用方降级为串行。
    """
    n = len(dep_lists)
    title_idx: dict[str, int] = {}
    for i, t in enumerate(titles):
        if isinstance(t, str) and t.strip():
            title_idx.setdefault(t.strip(), i)

    def resolve_one(dep: str) -> int | None:
        d = (dep or "").strip()
        if not d:
            return None
        if d in title_idx:
            return title_idx[d]
        m = re.search(r"\d+", d)
        if m:
            k = int(m.group()) - 1  # 模型习惯写“第 1 步”，这里转成 0 基下标
            if 0 <= k < n:
                return k
        return None

    deps: list[list[int]] = []
    for dl in dep_lists:
        cur: list[int] = []
        for d in dl or []:
            k = resolve_one(d)
            if k is not None and k not in cur:
                cur.append(k)
        deps.append(cur)

    # 迭代松弛求层级：level[i] = max(level[依赖]) + 1
    levels = [0] * n
    for _ in range(n + 1):
        changed = False
        for i in range(n):
            base = max([levels[d] + 1 for d in deps[i]], default=0)
            if base > levels[i]:
                levels[i] = base
                changed = True
        if not changed:
            break
    else:
        return None  # 未收敛，多半有环

    # 环检测：若存在依赖的层级 ≥ 自己，说明成环
    for i in range(n):
        for d in deps[i]:
            if levels[d] >= levels[i]:
                return None

    return [lv + 1 for lv in levels]


def resolve_task_groups(raw_items: list[Any]) -> list[int]:
    """
    把模型返回的原始条目解析成「执行批次序号」列表（从 1 开始递增）。

    优先级：
      1. 任一条目给了 depends_on → 由依赖推导层级（成环则降级）；
      2. 否则任一条目给了 group → 直接采用，未标注的条目各自独立成一批；
      3. 什么都没给 → 全部串行（每个任务一批）。
    """
    n = len(raw_items)
    if n == 0:
        return []

    dict_items = [it if isinstance(it, dict) else {} for it in raw_items]

    # 1) depends_on
    dep_lists = [_extract_deps(it) for it in dict_items]
    if any(d is not None for d in dep_lists):
        titles = []
        for it in dict_items:
            t = ""
            for k in _TITLE_KEYS:
                v = it.get(k)
                if isinstance(v, str) and v.strip():
                    t = v.strip()
                    break
            titles.append(t)
        levels = _levels_from_deps(dep_lists, titles)
        if levels:
            return levels

    explicit = [_extract_group(it) for it in dict_items]

    # keys[i] 用来判断“是否同一批”：必须**每项都可比较且同批才相等**。
    # 坑：不能直接用 explicit[i] 做比较 —— 未标注 group 的条目值全是 None，
    #     彼此相等会被误判成“同一批”，导致整份计划被压成一批（全都并行）。
    if any(g is not None for g in explicit):
        # 2) group：显式值直接用；未标注的用小数错开，各自独立成一批
        keys: list[float] = []
        last = 1.0
        frac = 0
        for g in explicit:
            if g is not None:
                last = float(g)
                frac = 0
                keys.append(last)
            else:
                frac += 1
                keys.append(last + frac * 1e-3)
        order = sorted(range(n), key=lambda i: keys[i])
    else:
        # 3) 无提示：全串行 —— 每个任务各自一批，保持原顺序
        keys = [float(i) for i in range(n)]
        order = list(range(n))

    # 压成连续的批次号：key 相同者为同一批（可并行），不同者递增
    groups = [0] * n
    prev_key: Any = object()  # 哨兵，确保第一项必定新开一批
    level = 0
    for i in order:
        if keys[i] != prev_key:
            level += 1
            prev_key = keys[i]
        groups[i] = level
    return groups


def plan_tasks(
    prompt: str,
    config: dict[str, Any] | None = None,
    call_llm: Callable | None = None,
    conversation: list[dict] | None = None,
    max_tasks: int = 8,
) -> list[dict]:
    """
    把用户的复杂需求拆解为结构化任务清单。

    参数:
        prompt:       用户的原始需求文本（必填）。
        config:       可选，覆盖默认模型配置（model_id / api_base / api_key）。
        call_llm:     用于真正调用大模型的可调用对象（缺省从 app.llm 懒加载）。
        conversation: 可选，已有的对话历史（非 system 消息），作为规划上下文，使计划更贴合语境。
        max_tasks:    任务数量上限（默认 8），防止模型过度发散。
    返回:
        list[dict]，每项形如 {"title": str, "instruction": str, "group": int}。
        已按 group 升序稳定排序（同组内保持模型给出的顺序），可直接按此顺序执行。
        若模型未给出可用清单，则降级为单个任务（instruction 即原需求）。
    """
    if call_llm is None:
        from .llm import call_llm as _call  # lazy import，避免循环依赖

        call_llm = _call

    conv = [m for m in (conversation or []) if isinstance(m, dict) and m.get("role") != "system"]
    user_content = (
        "请基于以上对话（如有），为下面的需求拆解执行任务：\n\n需求：\n" + prompt
    )
    messages: list[dict] = [{"role": "system", "content": PLAN_SYSTEM_PROMPT}]
    if conv:
        # 仅取最近若干轮作为上下文，避免把过长的历史塞进规划请求
        messages += conv[-12:]
    messages.append({"role": "user", "content": user_content})

    # 任务规划 1024 预算同样禁不起 thinking：强制关闭，不跟随主对话开关
    raw = call_llm(messages, config=config, temperature=0.3,
                   max_tokens=1024, force_disable_thinking=True)
    if not isinstance(raw, str):
        raw = str(raw)

    arr = _extract_json_array(raw)
    pairs: list[tuple[Any, dict]] = []
    if arr:
        for it in arr:
            t = _normalize_task(it)
            if t:
                pairs.append((it, t))
    pairs = pairs[:max_tasks]

    if not pairs:
        # 降级：模型没给出可用的清单，直接把原需求当成一个任务执行
        return [{"title": "直接执行", "instruction": prompt, "group": 1}]

    groups = resolve_task_groups([raw_it for raw_it, _ in pairs])
    tasks: list[dict] = []
    for (_, t), g in zip(pairs, groups):
        t["group"] = g
        tasks.append(t)

    # 稳定排序：按批次升序；同批次内保持模型给出的顺序
    tasks.sort(key=lambda x: x["group"])
    return tasks


def normalize_agent_tasks(raw_items: Any, max_tasks: int = 6) -> list[dict]:
    """
    把 Agent（run_tasks 工具调用）给出的原始任务清单归一化为
        [{"title": str, "instruction": str, "group": int}, ...]

    与 plan_tasks 的区别：入参是工具调用参数（模型当场判断拆分），
    不是重新规划一遍；这里只做字段归一化、数量裁剪与批次推导。
    无效/为空时返回 []，由调用方决定降级（让 Agent 直接回答）。

    批次默认语义（与 run_tasks 工具描述一致）：
      - 所有子任务都没标 group/depends_on → **全部并行**（group=1）——
        Agent 主动调用拆分工具即表示它判断这些子任务相互独立；
      - 有子任务标注了 → 按 resolve_task_groups 的显式分组规则解析。
    """
    if not isinstance(raw_items, list):
        return []
    items = raw_items[:max_tasks]
    # 是否有人提供批次/依赖信息
    has_group_info = any(
        _extract_group(it) is not None or _extract_deps(it) is not None
        for it in items if isinstance(it, dict)
    )
    if not has_group_info:
        # 无人标注：统一按“可并行”处理（写入显式 group=1，
        # 否则 resolve_task_gasks 会把未标注项全排成串行批次）
        items = [dict(it, group=1) if isinstance(it, dict) else it for it in items]
    pairs: list[tuple[Any, dict]] = []
    for it in items:
        t = _normalize_task(it)
        if t:
            pairs.append((it, t))
    if not pairs:
        return []
    groups = resolve_task_groups([raw_it for raw_it, _ in pairs])
    out: list[dict] = []
    for (_, t), g in zip(pairs, groups):
        t["group"] = g
        out.append(t)
    out.sort(key=lambda x: x["group"])
    return out
