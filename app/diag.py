# -*- coding: utf-8 -*-
"""诊断日志（2026-12-30）：把「静默吞掉」的异常留痕，但不污染主流程。

背景：全仓有 96 处 ``except Exception: pass`` —— 落盘失败、MCP 握手失败、
记忆固化失败……全都无声。出问题时只能靠猜（例如 save_context 失败 → 下一轮
历史悄悄变短，用户只看到"它忘了"）。但也不能直接 print：这些异常绝大多数
发生在**回合进行中**，任何写 stdout 的动作都可能插进 SSE 流或启动横幅里。

纪律：
1. 一律走 logging（logger 名 ``dsone.*``），不在这里做 handler 配置——
   handler 由 app/server.py 的 setup_logging() 统一装，库模块只 getLogger。
2. 默认级别 WARNING：正常路径零输出，不增加任何 I/O。
3. 高频路径（每轮/每事件）请用 debug()，不要用 warn()，否则日志会被刷屏。
4. 本模块自身绝不抛异常：格式化 / 编码失败都吞掉，诊断不能变成新故障。
"""
from __future__ import annotations

import logging
import os

_ROOT = "dsone"


def get_logger(name: str = "") -> logging.Logger:
    """取 ``dsone.<name>`` logger（name 为空则取根）。"""
    return logging.getLogger(f"{_ROOT}.{name}" if name else _ROOT)


def debug(name: str, msg: str, *args, **kw) -> None:
    get_logger(name).debug(msg, *args, **kw)


def info(name: str, msg: str, *args, **kw) -> None:
    get_logger(name).info(msg, *args, **kw)


def warn(name: str, msg: str, *args, **kw) -> None:
    get_logger(name).warning(msg, *args, **kw)


def warn_exc(name: str, msg: str, exc: BaseException | None = None,
             *args, **kw) -> None:
    """留痕一个被吞掉的异常（带 traceback）。

    典型用法::

        try:
            save_context(folder, full)
        except Exception as e:
            warn_exc("turn", "落盘上下文失败", e)

    ``exc`` 省略时自动取当前 ``sys.exc_info()``，方便在 except 块里直接调用。
    """
    log = get_logger(name)
    try:
        log.warning(msg, *args, exc_info=exc, **kw)
    except Exception:      # noqa: BLE001  诊断日志绝不能反过来搞挂主流程
        pass


def setup_logging(level: str | int | None = None, *, stream=None) -> logging.Handler | None:
    """装 root handler（幂等：重复调用只调整级别，不叠加 handler）。

    level 取值优先级：显式参数 > 环境变量 ``DSONE_LOG_LEVEL`` > WARNING。
    返回装上的 handler（便于测试断言），未装则返回 None。
    """
    root = logging.getLogger(_ROOT)
    if level is None:
        level = env_level()
    if isinstance(level, str):
        level = getattr(logging, level.upper(), None) or logging.WARNING
    if not root.handlers:
        h = logging.StreamHandler(stream) if stream is not None \
            else logging.StreamHandler()
        h.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-5s [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))
        root.addHandler(h)
    root.setLevel(level)
    # 不向 root 传播：避免与第三方库的 root 配置互相打两遍
    root.propagate = False
    return root.handlers[0] if root.handlers else None


def env_level() -> str:
    """环境变量 DSONE_LOG_LEVEL（DEBUG / INFO / WARNING / ERROR），默认 WARNING。"""
    return (os.environ.get("DSONE_LOG_LEVEL") or "WARNING").strip().upper()
