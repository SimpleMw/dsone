"""
dsone 唯一入口：启动本地大模型对话 Web 服务。

运行（在 dsone/ 目录下）：
    python main.py
默认监听 http://127.0.0.1:4466
"""
from app.server import run_server

if __name__ == "__main__":
    run_server()
