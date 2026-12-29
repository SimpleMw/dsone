# -*- coding: utf-8 -*-
"""记忆预检索（2026-11-28）：每轮回合开始自动检索相关记忆并注入上下文。

设计要点（与缓存纪律绑定，改动前必读）：
1. 注入块是**独立 user 消息**，插在「末条 user 之前」——末条 user 保持纯净，
   KVMem 把末条 user 整体当 query 的检索质量不受影响。
2. 块 id 形如 ``mem:<digest>``（digest = 命中行 sha1 前 12 位），内容确定、
   写盘后**永不改写/重排**（与 _runtime_base 同纪律）。
3. **指纹去重**：digest 已出现在本会话历史中 → 不注入。块数量 ≈ 话题切换
   次数而非轮次数，历史不被记忆块灌水。
4. 落盘：finally 里把块按同一相对位置（末条 user 之前）写进 full；
   下一轮 merge_disk_trace 按 _memory_block.anchor（末条 user 的 id）把块
   补回到锚点之前——与本轮模型所见位置逐 token 一致，前缀缓存零损失。
5. 任何异常静默降级（返回 None），绝不影响回合主流程。
"""
from __future__ import annotations

import hashlib
import logging
import re
from . import diag

log = diag.get_logger("memory")

BLOCK_MARKER = "【相关长期记忆】"


def _digest(hits: list) -> str:
    """命中行集合的稳定指纹：与顺序无关（排序后 sha1 前 12 位）。"""
    keys = sorted((h.get("topic") or "", h.get("line") or "") for h in hits)
    raw = "\n".join(t + "\u0000" + l for t, l in keys)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _last_user_index(messages: list) -> int | None:
    idx = None
    for i, m in enumerate(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            idx = i
    return idx


def existing_digests(messages: list) -> set:
    """历史中已注入块 + 即将注入块的 digest 集合（去重依据）。"""
    out = set()
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        mb = m.get("_memory_block")
        if isinstance(mb, dict) and mb.get("digest"):
            out.add(str(mb["digest"]))
    return out


def build_memory_block(query: str, cfg: dict, messages: list) -> dict | None:
    """预检索并构造注入块；无需注入时返回 None。

    cfg = TOOLS_CONFIG["memory"]（读 prefetch_enabled / prefetch_top_n /
    prefetch_min_chars）。messages = 本轮进入模型的完整列表（含末条 user）。
    """
    try:
        if not cfg.get("prefetch_enabled", True):
            return None
        q = str(query or "").strip()
        min_chars = int(cfg.get("prefetch_min_chars") or 4)
        if len(q) < min_chars:
            return None
        from .tools import _memory_search_hits
        top_n = max(1, int(cfg.get("prefetch_top_n") or 3))
        hits = _memory_search_hits(q, top_n * 3, cfg)[:top_n]
        if not hits:
            return None
        digest = _digest(hits)
        if digest in existing_digests(messages):
            return None
        idx = _last_user_index(messages)
        if idx is None:
            return None
        anchor_id = str(messages[idx].get("id") or "")
        lines = [f"- [{h.get('topic') or '?'}] {h.get('line') or ''}" for h in hits]
        content = (BLOCK_MARKER + "（服务端自动预检索注入，供参考；"
                   "可用 memory 工具深查）\n" + "\n".join(lines))
        return {
            "id": "mem:" + digest,
            "role": "user",
            "content": content,
            "include_in_context": True,
            "_memory_block": {"digest": digest, "anchor": anchor_id},
        }
    except Exception as e:
        log.debug("记忆预检索注入失败（降级为不注入）: %r", e)
        return None


def inject_memory_block(managed: list, block: dict | None) -> list:
    """把块插进 managed 的末条 user 之前（返回 managed，可能原对象）。"""
    if not block:
        return managed
    idx = _last_user_index(managed)
    if idx is None:
        return managed
    managed.insert(idx, block)
    return managed


def append_for_persist(full: list, block: dict | None) -> list:
    """落盘用：把块按「锚点 user 之前」的相对位置放进 full。

    锚点在 full 中不存在时（异常路径）退化为 append 末尾——落盘顺序与
    模型所见不一致只影响该轮的下一轮前缀，不影响正确性。
    """
    if not block:
        return full
    anchor = str((block.get("_memory_block") or {}).get("anchor") or "")
    for i, m in enumerate(full):
        if isinstance(m, dict) and str(m.get("id") or "") == anchor:
            full.insert(i, block)
            return full
    full.append(block)
    return full
