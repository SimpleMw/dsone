"""MCP 服务：提供打招呼工具

入参: name (str) - 名字
出参: greeting (str) - 打招呼语句
"""
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("greeting")


@mcp.tool()
def greet(name: str) -> str:
    """根据名字生成一句打招呼语。

    Args:
        name: 要打招呼的名字
    Returns:
        打招呼语句，例如 "你好，张三！"
    """
    if not name or not name.strip():
        raise ValueError("name 不能为空")
    return f"你好，{name.strip()}！👋"


if __name__ == "__main__":
    # stdio 传输：适合被 Claude Desktop / MCP 客户端拉起
    mcp.run()
