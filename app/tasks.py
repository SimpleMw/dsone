"""
任务分解与执行：把复杂请求拆成多个子任务并按批次执行（plan-and-execute）。

与 context_manager 的「拆给大模型」是同一思路的延伸：
- context_manager 负责“历史太长时如何压缩 / 丢弃”再交给模型；
- tasks 负责“请求太复杂时如何拆成多步”再交给模型，并逐步累积上下文执行。

本模块只做“拆”：
- normalize_agent_tasks：归一化 Agent（run_tasks 工具调用）给出的任务清单。

任务除了 title / instruction，还带一个 **group（执行批次）**：
    同一 group 的任务互不依赖、可以同时进行（并行）；
    不同 group 必须按序号从小到大先后执行（后一批依赖前一批的产出）。
这样前端就能把任务画成真正的流程图：串行是一条链，可并行是多分支再汇聚。

执行循环（run_tasks 工具在 agent_loop 内按批次并行/串行执行子任务）。
"""
from __future__ import annotations

import json
import re
from typing import Any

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




def normalize_agent_tasks(raw_items: Any, max_tasks: int = 6) -> list[dict]:
    """
    把 Agent（run_tasks 工具调用）给出的原始任务清单归一化为
        [{"title": str, "instruction": str, "group": int}, ...]

    入参是工具调用参数（模型当场判断拆分）；这里只做字段归一化、
    数量裁剪与批次推导。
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
