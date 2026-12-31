"""多渠道通知推送：把会话级事件推到手机（当前实现：飞书企业自建应用机器人）。

配置：config.json 顶层 notify 段（app/config.py 的 NOTIFY_CONFIG 加载并
归一化，reload_config 热重载）。结构按渠道嵌套，事件开关全局：

{
  "notify": {
    "feishu": {
      "enabled": true,
      "app_id": "cli_xxx",
      "app_secret": "xxx",
      "open_id": "ou_xxx",          # 收件人（飞书用户 open_id）
      "base_url": "https://dsone.dd-wxp.fun:4467"   # 推送按钮跳转用
    },
    "events": {
      "push_chat_done": true,       # 对话回合完成时推送
      "push_job_done": true,        # 定时任务完成时推送
      "push_approval": true,        # 权限审批等待时推送
      "push_restart": true          # 服务重启开始 / 完成时推送
    }
  }
}

旧版扁平结构（顶层直接 app_id/app_secret/open_id + 事件开关）读时由
config.normalize_notify_cfg 自动收进 feishu 子段，无需手工迁移。

扩展新渠道（如微信 / 钉钉）：
1. 在本文件写 _send_xxx(cfg, title, md, url) 并登记进 _CHANNEL_SENDERS；
2. app/config.py 的 _NOTIFY_CHANNEL_FIELD_SCHEMA 加该渠道字段表；
3. 前端设置页渠道卡片按同一份字段表渲染（app-*.js 的 NOTIFY_CHANNEL_FIELDS）。
调用方（push_card / notify_*）零改动——遍历所有启用渠道各自发送。

设计：
* 所有发送都在 daemon 线程里做，绝不阻塞 agent 主流程 / SSE 流；
* tenant_access_token 进程内缓存（有效期 2h，提前 60s 续）；
* 任何异常只打印不抛出——推送失败不能影响主业务。
"""
from __future__ import annotations

import json
import threading
import time

from . import diag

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


def _merge_channels(global_cfg: dict, override: dict | None) -> dict:
    """任务级 / 工作空间级渠道配置覆盖全局：非空字段逐渠道合并，缺省回落全局。

    返回 {渠道: {字段}}。override 与全局同构（{渠道: {...}}），
    新增渠道无需改这里。
    """
    merged: dict[str, dict] = {}
    subs = override if isinstance(override, dict) else {}
    for ck, gsub in (global_cfg or {}).items():
        if ck == "events" or not isinstance(gsub, dict):
            continue
        merged[ck] = dict(gsub)
    for ck, osub in subs.items():
        if ck == "events" or not isinstance(osub, dict):
            continue
        cur = dict(merged.get(ck) or {})
        for k, v in osub.items():
            if k == "enabled":
                cur[k] = bool(v)
            elif v is not None and str(v).strip():
                cur[k] = str(v).strip()
            # 空串 / None = 不覆盖，回落全局
        merged[ck] = cur
    return merged


def _merge_events(global_cfg: dict, override: dict | None) -> dict:
    """事件开关：任务级可覆盖全局（如某任务不推 job_done）。"""
    evs = dict((global_cfg or {}).get("events") or {})
    sub = (override or {}).get("events") if isinstance(override, dict) else None
    if isinstance(sub, dict):
        for k, v in sub.items():
            evs[k] = bool(v)
    return evs


# 渠道注册表：渠道名 -> 发送函数。新渠道实现 _send_xxx 后在此登记一行，
# push_card 自动遍历所有启用渠道分发（各自独立线程，互不影响）。
_CHANNEL_SENDERS = {
    "feishu": _send_card,
}


# 各渠道必填字段（enabled 之外的完整性检查）；未登记的渠道只要求 enabled。
_CHANNEL_REQUIRED = {
    "feishu": ("app_id", "open_id"),
    "wechat": ("webhook",),
}


def _channel_ready(ck: str, cfg: dict) -> bool:
    """渠道是否配置完整（enabled + 该渠道必填字段）。"""
    if not cfg.get("enabled"):
        return False
    for k in _CHANNEL_REQUIRED.get(ck, ()):
        if not str(cfg.get(k) or "").strip():
            return False
    return True


def push_card(title: str, md: str, url: str = "",
              override: dict | None = None, sync: bool = False) -> bool:
    """向所有已启用渠道发一条卡片；返回是否有渠道受理。

    默认异步（每渠道一个 daemon 线程，不阻塞调用方）；sync=True 时同步
    逐个发送并等待完成——供进程即将退出的调用方（如 restart_watchdog）
    使用，避免线程随进程被杀、请求发不出去。

    override：任务级 / 工作空间级 notify 配置（jobs.json，与全局同构的
    {渠道: {...}, "events": {...}}），非空字段覆盖全局 config.json；
    不传 = 纯全局配置。
    """
    channels = _merge_channels(NOTIFY_CONFIG, override)
    ready = {ck: dict(c) for ck, c in channels.items()
             if ck in _CHANNEL_SENDERS and _channel_ready(ck, c)}
    if not ready or requests is None:
        return False

    def _send_one(ck: str, cfg: dict) -> None:
        try:
            _CHANNEL_SENDERS[ck](cfg, title, md, url)
        except Exception as e:  # noqa: BLE001
            print(f"[notify] {ck} 推送失败: {type(e).__name__}: {e}")

    if sync:
        for ck, cfg in ready.items():
            _send_one(ck, cfg)
        return True

    for ck, cfg in ready.items():
        threading.Thread(target=_send_one, args=(ck, cfg),
                         name=f"dsone-notify-{ck}", daemon=True).start()
    return True


def _default_base_url() -> str:
    """重启等全局事件没有任务级覆盖：取任一渠道配置的 base_url（优先飞书）。"""
    for ck in ("feishu",) + tuple(_CHANNEL_SENDERS):
        sub = (NOTIFY_CONFIG or {}).get(ck) or {}
        if isinstance(sub, dict) and str(sub.get("base_url") or "").strip():
            return str(sub["base_url"]).strip()
    return ""


def _md_escape(text: str) -> str:
    """飞书 markdown 不渲染代码块/标题，压成纯文本段落。"""
    return (text or "").replace("\r\n", "\n").strip()


def notify_job_done(session_name: str, job_name: str,
                    result: str, session_url: str = "",
                    override: dict | None = None) -> bool:
    """定时任务完成 → 手机飞书。override = 任务级通知配置（见 push_card）。"""
    evs = _merge_events(NOTIFY_CONFIG, override)
    if not evs.get("push_job_done", True):
        return False
    ok = False
    try:
        ok = bool(result or "").strip()
    except Exception as e:
        diag.warn_exc("notify", "解析推送结果失败", e)
    body = _md_escape(str(result or ""))[:500]
    if not body:
        body = "（本轮未产生文字结果，详见会话）"
    title = f"⏰ 定时任务「{job_name}」完成"
    return push_card(title, f"**会话**：{session_name}\n\n{body}", session_url,
                    override=override)


def notify_chat_done(session_name: str, text: str,
                     session_url: str = "") -> bool:
    """对话回合完成 → 手机飞书（浏览器关着时知道结果出来了）。"""
    if not (NOTIFY_CONFIG.get("events") or {}).get("push_chat_done"):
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
    if not (NOTIFY_CONFIG.get("events") or {}).get("push_approval", True):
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
    if not (NOTIFY_CONFIG.get("events") or {}).get("push_restart", True):
        return False
    md = ("**旧实例**：`%s`（pid=%s）\n\n"
          "等待在途回合结束后退出，watchdog 拉起新进程并验证健康。"
          % ((old_instance or "未知")[:8], old_pid or "?"))
    # sync=True：server 推完即进入退出倒计时，异步线程可能来不及发完
    return push_card("🔄 dsone 服务开始重启", md, _default_base_url(),
                     sync=True)


def notify_restart_done(old_instance: str = "", new_instance: str = "",
                        new_pid: int = 0, elapsed: float = 0.0) -> bool:
    """新进程通过 /api/health（pid + instance_id 都变了）→ 手机飞书。"""
    if not (NOTIFY_CONFIG.get("events") or {}).get("push_restart", True):
        return False
    md = ("**旧实例**：`%s` → **新实例**：`%s`（pid=%s）\n\n"
          "健康检查通过，用时 %.1fs。"
          % ((old_instance or "未知")[:8], (new_instance or "未知")[:8],
             new_pid or "?", elapsed))
    return push_card("✅ dsone 服务重启完成", md, _default_base_url())
