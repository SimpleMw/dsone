"""
可选的命令行对话示例（非 Web 服务入口）：通过 app.llm.call_llm 直接调用本地模型。

运行（在 dsone/ 目录下）：
    python scripts/demo_chat.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.llm import call_llm
from app.config import DEFAULT_CONFIG
from app.prompt import SYSTEM_PROMPT


def demo() -> None:
    # 如需切换模型 / 地址，在此覆盖默认配置
    config = {
        **DEFAULT_CONFIG,
        "model_id": "qwen3.8-27b",  # 替换为你 llama-server 实际托管的模型
    }

    # 标准 messages 格式（system + user）
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "用一句话解释什么是大模型推理。"},
    ]

    # 仅取文本；思考模型需要给足 max_tokens 才会产出正文
    reply = call_llm(messages, config=config, max_tokens=1024)
    print("模型回复（文本）：")
    print(reply)

    # 如需完整消息（含 role 等），把 return_full=True 打开：
    # full = call_llm(messages, config=config, return_full=True)
    # print(full)


if __name__ == "__main__":
    demo()
