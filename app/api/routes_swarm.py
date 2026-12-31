"""Swarm 多智能体协同群聊的 API 路由。

端点（全部 /api/swarm/*）：
  GET  /api/swarm/agents          智能体注册表
  POST /api/swarm/agent/save      新增/更新智能体
  POST /api/swarm/agent/delete    删除智能体
  GET  /api/swarm/groups          群列表
  POST /api/swarm/group/create    建群（mode=coordinate|debate|free, rounds=N）
  POST /api/swarm/group/delete    删群
  GET  /api/swarm/group           群详情（含消息流）
  POST /api/swarm/group/run       启动群任务（SSE 流式推送协同过程）
  POST /api/swarm/group/stop      停止群任务
  POST /api/swarm/group/join      用户插话

SSE 事件类型（swarm_start / swarm_dispatch / swarm_member_start /
swarm_member_done / swarm_member_error / swarm_message / swarm_event /
swarm_error / swarm_done），前端 app-swarm.js 消费。
"""
from __future__ import annotations

import json
import threading
import uuid

from .. import swarm


def _sse_headers(self):
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
    self.send_header("Cache-Control", "no-cache")
    self.send_header("X-Accel-Buffering", "no")
    self.send_header("Connection", "close")
    self.end_headers()


def _make_sse(self, stop_event):
    """返回一个线程安全的 SSE 推送函数（群内多成员线程共写一条流）。"""
    sse_lock = threading.Lock()

    def sse(obj: dict) -> None:
        with sse_lock:
            try:
                self.wfile.write(
                    ("data: " + json.dumps(obj, ensure_ascii=False)
                     + "\n\n").encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError, OSError):
                stop_event.set()

    return sse


# ===================== 智能体注册表 =====================

def _handle_agents_get(self):
    self._json(200, {"ok": True, "agents": swarm.list_agents()})


def _handle_agent_save(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    agent = swarm.save_agent(
        str(payload.get("id") or ""),
        name=payload.get("name"),
        persona=payload.get("persona"),
        color=payload.get("color"),
        model_id=payload.get("model_id"))
    self._json(200, {"ok": True, "agent": agent})


def _handle_agent_delete(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    try:
        ok = swarm.delete_agent(str(payload.get("id") or ""))
    except ValueError as e:
        self._json_error(400, str(e))
        return
    self._json(200, {"ok": ok})


# ===================== 群管理 =====================

def _handle_groups_get(self):
    self._json(200, {"ok": True, "groups": swarm.list_groups()})


def _handle_group_create(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    member_ids = payload.get("member_ids") or []
    if not isinstance(member_ids, list) or not member_ids:
        self._json_error(400, "member_ids 必须是非空数组")
        return
    try:
        group = swarm.create_group(
            str(payload.get("name") or ""),
            [str(x) for x in member_ids],
            coordinator_id=payload.get("coordinator_id"),
            goal=str(payload.get("goal") or ""),
            member_notes=payload.get("member_notes") or {},
            file_isolation=bool(payload.get("file_isolation")),
            mode=str(payload.get("mode") or "coordinate"),
            rounds=int(payload.get("rounds") or 6),
            free_speech=payload.get("free_speech"),
            free_rounds=payload.get("free_rounds"),
            free_turns=payload.get("free_turns"),
            free_interval=payload.get("free_interval"),
            max_rounds=payload.get("max_rounds"))
    except ValueError as e:
        self._json_error(400, str(e))
        return
    self._json(200, {"ok": True, "group": group})


def _handle_group_delete(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    ok = swarm.delete_group(str(payload.get("id") or ""))
    self._json(200, {"ok": ok})


def _handle_group_get(self):
    from urllib.parse import urlparse, parse_qs
    qs = parse_qs(urlparse(self.path).query or "")
    gid = str((qs.get("id") or [""])[0]).strip()
    if not gid:
        self._json_error(400, "id 必填")
        return
    group = swarm.get_group(gid)
    if not group:
        self._json_error(404, "群不存在")
        return
    self._json(200, {"ok": True, "group": group})


def _handle_group_blackboard(self):
    from urllib.parse import urlparse, parse_qs
    qs = parse_qs(urlparse(self.path).query or "")
    gid = str((qs.get("id") or [""])[0]).strip()
    if not gid:
        self._json_error(400, "id 必填")
        return
    bb = swarm.get_blackboard(gid)
    if bb is None:
        self._json_error(404, "群黑板不存在（群任务尚未运行）")
        return
    self._json(200, {"ok": True, "blackboard": bb})


def _handle_group_join(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    gid = str(payload.get("id") or "")
    content = str(payload.get("content") or "").strip()
    if not content:
        self._json_error(400, "content 不能为空")
        return
    ok = swarm.join_group(gid, content)
    self._json(200, {"ok": ok})


def _handle_member_control(self):
    """用户侧成员控制：pause / resume / cancel 某个正在运行的成员。"""
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    gid = str(payload.get("id") or "")
    name = str(payload.get("agent") or "").strip()
    action = str(payload.get("action") or "").strip()
    if not name or not action:
        self._json_error(400, "agent 与 action 不能为空")
        return
    result = swarm.member_control(gid, name, action)
    self._json(200 if result.get("ok") else 400, result)


def _handle_group_stop(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    ok = swarm.stop_group(str(payload.get("id") or ""))
    self._json(200, {"ok": ok})


# ===================== 启动群任务（SSE） =====================

def _handle_group_run(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, "JSON 解析失败：" + payload["_parse_error"])
        return
    gid = str(payload.get("id") or "")
    group = swarm.get_group(gid)
    if not group:
        self._json_error(404, "群不存在")
        return
    stop_event = threading.Event()
    _sse_headers(self)
    sse = _make_sse(self, stop_event)
    # 群任务在后台线程跑（阻塞式协调者循环），SSE 连接保持推送。
    t = threading.Thread(target=swarm.run_group,
                         args=(gid,), kwargs={"sse": sse,
                                              "stop_event": stop_event},
                         daemon=True, name="swarm-run-" + gid)
    t.start()
    # 保持连接直到群任务结束（或客户端断开触发 stop_event）。
    t.join()
