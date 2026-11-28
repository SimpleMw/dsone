"""飞书推送（企业自建应用机器人）：把会话级事件推到手机飞书单聊。

配置：config.json 顶层 notify 段（app/config.py 的 NOTIFY_CONFIG 加载，
reload_config 热重载）：

{
  "notify": {
    "enabled": true,
    "app_id": "cli_xxx",
    "app_secret": "***",
    "open_id": "ou_xxx",          # 收件人（飞书用户 open_id）
    "base_url": "https://dsone.dd-wxp.fun:4467",   # 推送按钮跳转用
    "push_chat_done": true,       # 对话回合完成时推送
    "push_job_done": true,        # 定时任务完成时推送
    "push_restart": true          # 服务重启开始 / 完成时推送
  }
}

设计：
* 所有发送都在 daemon 线程里做，绝不阻塞 agent 主流程 / SSE 流；
* tenant_access_token 进程内缓存（有效期 2h，提前 60s 续）；
* 任何异常只打印不抛出——推送失败不能影响主业务。
"""
from __future__ import annotations

import json
import threading
import time

try:
    import requests
except ImportError:  # requests 是项目既有依赖（llm.py 用），这里防御性兜底
    requests = None  # type: ignore

from .config import NOTIFY_CONFIG

_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
_SEND_URL = ("https://open.feishu.cn/open-apis/im/v1/messages"
             "?receive_id_type=open_id")

_tok_lock = threading.Lock()
_tok: dict = {"t": "", "exp": 0.0}


def _tenant_token(app_id: str, app_secret: str) -> str:
    with _tok_lock:
        if _tok["t"] and time.time() < _tok["exp"] - 60:
            return _tok["t"]
        r = requests.post(_TOKEN_URL,
                          json={"app_id": app_id, "app_secret": app_secret},
                          timeout=10)
        d = r.json()
        if d.get("code") != 0:
            raise RuntimeError(f"获取 tenant_access_token 失败: {d}")
        _tok["t"] = d["tenant_access_token"]
        _tok["exp"] = time.time() + int(d.get("expire") or 7200)
        return _tok["t"]


def _send_card(cfg: dict, title: str, md: str, url: str) -> None:
    elements: list[dict] = [{"tag": "markdown", "content": md}]
    if url:
        elements.append({"tag": "action", "actions": [
            {"tag": "button",
             "text": {"tag": "plain_text", "content": "打开会话"},
             "url": url}]})
    card = {"header": {"title": {"tag": "plain_text", "content": title}},
            "elements": elements}
    r = requests.post(
        _SEND_URL,
        headers={"Authorization": f"Bearer {_tenant_token(cfg['app_id'], cfg['app_secret'])}"},
        json={"receive_id": cfg["open_id"],
              "msg_type": "interactive",
              "content": json.dumps(card, ensure_ascii=False)},
        timeout=10)
    d = r.json()
    if d.get("code") != 0:
        raise RuntimeError(f"飞书发消息失败: {d}")


def _merge_cfg(override: dict | None) -> dict:
    """任务级 notify 覆盖全局 config.json：只取 feishu 渠道白名单字段，缺省回落全局。"""
    cfg = dict(NOTIFY_CONFIG)
    sub = (override or {}).get("feishu") if isinstance(override, dict) else None
    if isinstance(sub, dict):
        for k in ("enabled", "app_id", "app_secret", "open_id", "base_url"):
            v = sub.get(k)
            if k == "enabled":
                cfg["enabled"] = bool(v)
            elif v is not None and str(v).strip():
                cfg[k] = str(v).strip()
    return cfg


def push_card(title: str, md: str, url: str = "",
              override: dict | None = None, sync: bool = False) -> bool:
    """发一条飞书卡片；返回是否已受理（未启用/缺配置返回 False）。

    默认异步（daemon 线程，不阻塞调用方）；sync=True 时同步发送并等待
    完成，返回 True/False 表示是否真正送达——供进程即将退出的调用方
    （如 restart_watchdog）使用，避免线程随进程被杀、请求发不出去。

    override：任务级 notify 配置（jobs.json 的 notify.feishu），非空字段
    覆盖全局 config.json 的 notify 段；不传 = 纯全局配置。
    """
    cfg = _merge_cfg(override)
    if not cfg.get("enabled") or not cfg.get("app_id") or not cfg.get("open_id"):
        return False
    if requests is None:
        return False

    if sync:
        try:
            _send_card(cfg, title, md, url)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[notify] 飞书推送失败: {type(e).__name__}: {e}")
            return False

    def _run():
        try:
            _send_card(cfg, title, md, url)
        except Exception as e:  # noqa: BLE001
            print(f"[notify] 飞书推送失败: {type(e).__name__}: {e}")

    threading.Thread(target=_run, name="dsone-notify", daemon=True).start()
    return True


def _md_escape(text: str) -> str:
    """飞书 markdown 不渲染代码块/标题，压成纯文本段落。"""
    return (text or "").replace("\r\n", "\n").strip()


def notify_job_done(session_name: str, job_name: str,
                    result: str, session_url: str = "",
                    override: dict | None = None) -> bool:
    """定时任务完成 → 手机飞书。override = 任务级通知配置（见 push_card）。"""
    cfg = _merge_cfg(override)
    if not cfg.get("push_job_done", True):
        return False
    ok = False
    try:
        ok = bool(result or "").strip()
    except Exception:  # noqa: BLE001
        pass
    body = _md_escape(str(result or ""))[:500]
    if not body:
        body = "（本轮未产生文字结果，详见会话）"
    title = f"⏰ 定时任务「{job_name}」完成"
    return push_card(title, f"**会话**：{session_name}\n\n{body}", session_url,
                    override=override)


def notify_chat_done(session_name: str, text: str,
                     session_url: str = "") -> bool:
    """对话回合完成 → 手机飞书（浏览器关着时知道结果出来了）。"""
    cfg = dict(NOTIFY_CONFIG)
    if not cfg.get("push_chat_done"):
        return False
    body = _md_escape(text)[:500]
    if not body:
        body = "（本轮未产生文字结果，详见会话）"
    return push_card(f"✅ 「{session_name}」回复完成", body, session_url)


def notify_approval_required(session_name: str, command: str, reason: str,
                             session_url: str = "",
                             timeout_seconds: int = 300) -> bool:
    """权限审批等待中 → 手机飞书提醒（浏览器关着时也能知道在等审批）。

    审批动作仍需回到会话页面点击；卡片只负责把用户叫回来。
    """
    cfg = dict(NOTIFY_CONFIG)
    if not cfg.get("push_approval", True):
        return False
    cmd = _md_escape(command)
    if len(cmd) > 300:
        cmd = cmd[:300] + "…"
    reason = _md_escape(reason)
    if len(reason) > 300:
        reason = reason[:300] + "…"
    md = (f"**命令**：`{cmd}`\n\n"
          f"**原因**：{reason}\n\n"
          f"⏳ {timeout_seconds} 秒内未处理将自动拒绝，请尽快打开会话处理")
    return push_card(f"🔐 「{session_name}」需要授权", md, session_url)


def notify_restart_starting(old_instance: str = "", old_pid: int = 0) -> bool:
    """服务即将重启 → 手机飞书（浏览器关着 / 人在手机上也能感知）。"""
    cfg = dict(NOTIFY_CONFIG)
    if not cfg.get("push_restart", True):
        return False
    md = ("**旧实例**：`%s`（pid=%s）\n\n"
          "等待在途回合结束后退出，watchdog 拉起新进程并验证健康。"
          % ((old_instance or "未知")[:8], old_pid or "?"))
    # sync=True：server 推完即进入退出倒计时，异步线程可能来不及发完
    return push_card("🔄 dsone 服务开始重启", md, str(cfg.get("base_url") or ""),
                     sync=True)


def notify_restart_done(old_instance: str = "", new_instance: str = "",
                        new_pid: int = 0, elapsed: float = 0.0) -> bool:
    """新进程通过 /api/health（pid + instance_id 都变了）→ 手机飞书。"""
    cfg = dict(NOTIFY_CONFIG)
    if not cfg.get("push_restart", True):
        return False
    md = ("**旧实例**：`%s` → **新实例**：`%s`（pid=%s）\n\n"
          "健康检查通过，用时 %.1fs。"
          % ((old_instance or "未知")[:8], (new_instance or "未知")[:8],
             new_pid or "?", elapsed))
    return push_card("✅ dsone 服务重启完成", md, str(cfg.get("base_url") or ""))
