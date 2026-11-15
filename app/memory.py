"""
Agent 记忆：围绕工作空间的对话上下文读写与裁剪。

当前实现是对 workspace.context.json 的薄封装（见 workspace.py）；
后续可扩展为长期记忆（摘要、向量检索等）。
"""
from __future__ import annotations

from typing import Any

from .workspace import load_context, save_context


def get_messages(folder: str) -> list[dict[str, Any]]:
    """读取工作空间的完整对话历史；不存在时返回空列表。"""
    return load_context(folder) or []


def set_messages(folder: str, messages: list[dict[str, Any]]) -> None:
    """写入工作空间的对话历史。"""
    save_context(folder, messages)


def trim_messages(messages: list[dict[str, Any]], max_messages: int) -> list[dict[str, Any]]:
    """
    保留最近 max_messages 条消息（system 提示词始终保留在最前）。
    用于控制上下文长度，防止超出模型窗口。
    """
    if max_messages <= 0:
        return messages
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    return system + rest[-(max_messages - len(system)):]
