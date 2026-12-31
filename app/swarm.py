# -*- coding: utf-8 -*-
"""Swarm 多智能体协同群聊：全局智能体注册表 + 群 + 协调者循环。

设计要点（与 orchestrate 的关系）：
  - 黑板直接复用 orchestrator.Blackboard（文件锁 + 原子写 + 延迟投递全套）；
  - 智能体互发消息复用 steering.SteeringMailbox（轮边界注入），tid = 群id:成员名；
  - 协调者（coordinator）= 一个带 swarm_plan 工具的 agent loop：每轮看群聊记录
    + 黑板快照，决定下一步（派活 / 插话 / 收尾）。swarm_plan 通过 run_agent_loop
    的 custom_handler 钩子执行，不污染内置工具表；
  - 省算力：成果全部沉淀在黑板（tasks.<id>.result + blackboard 键值），后续
    智能体启动时上下文直接带黑板快照，不重复计算；
  - 每智能体单飞队列（_agent_locks）：同一 agent 的消息串行处理，跨 agent 并行。

落盘结构（全局，跨工作空间共享）：
  ~/.dsone/swarm/
    ├── registry.json     # 全局智能体注册表（所有群共享）
    ├── groups.json       # 群索引（id -> 元信息）
    └── {group_id}.json   # 单个群：成员 / 消息流 / 状态
  黑板在 ~/.dsone/orchestration/swarm-{group_id}.json（复用 Blackboard）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Callable

from .orchestrator import Blackboard
from .agent_loop import run_agent_loop, DEFAULT_MAX_ROUNDS
from .agent_tools_exec import _build_sub_tools
from .llm import _build_model
from .workspace import ws_data_dir
from .config import PROJECTS_ROOT
from . import config as cfg_mod
from . import worker_msgs
from . import steering as steer_mod

# ===================== 常量与默认值 =====================

SWARM_DIR_NAME = "swarm"
REGISTRY_FILE = "registry.json"
GROUPS_FILE = "groups.json"

AGENT_COLORS = ["#4f8cff", "#ff6b6b", "#51cf66", "#fcc419",
                "#cc5de8", "#20c997", "#ff922b", "#5c7cfa"]

DEFAULT_AGENT_PERSONA = (
    "你是一个专业、高效的智能体团队成员。"
    "发言简洁、结论先行；完成任务后把关键成果写入共享黑板，"
    "需要其他成员的数据时用 @名字 提及对方并说明需要什么。"
)

COORDINATOR_SYSTEM = """你是这个智能体协同群的协调者（coordinator）。你的职责：
1. 理解用户需求，把它拆解成可分派给成员的任务；
2. 每轮查看群聊记录与共享黑板，决定下一步动作；
3. 成员完成阶段性成果后，判断是否还需要新一轮工作，或可以收尾总结。

你必须调用 swarm_plan 工具来表达下一步动作（每轮一次）：
- swarm_plan(action="dispatch", assignee="成员名", instruction="...", depends_on=["任务id"])：
  给某个成员派发任务。instruction 要写清目标、验收标准、以及需要参考的黑板键。
- swarm_plan(action="speak", content="...")：以协调者身份在群里发言（同步/澄清/催进度）。
- swarm_plan(action="finish", summary="...")：任务完成，给出最终总结并结束本群任务。

规则：
- 派发任务前先看黑板：如果成果已经存在（黑板键或某成员的结果），不要重复派发；
- 一次最多派发 3 个任务，优先派发当前无依赖、可并行的任务；
- 成员在群里 @ 你求助时，及时回应或调整任务；
- 所有任务完成且结果可用时，调用 finish 收尾，summary 写最终结论。"""

# ===================== 辩论模式（mode="debate"）=====================
# 与协调者模式的区别：主持人不派活，只主持开场 / 轮次推进 / 收尾裁决；
# 成员按轮次轮流发言（正方→反方→…），发言落群消息流 kind="speech"。

DEBATE_HOST_SYSTEM = """你是这个智能体辩论群的主持人（moderator）。你不参与辩论、不表达立场，
只负责三件事：开场、推进轮次、收尾裁决。

你必须调用 swarm_plan 工具表达下一步动作（每次调用一次）：
- swarm_plan(action="speak", content="...")：开场时宣布辩题、规则与轮次安排。
- swarm_plan(action="dispatch", assignee="成员名", instruction="...")：
  让指定成员发言（推进轮次）。instruction 必须写清：
  ① 该成员本轮的立场（正方立论 / 反方驳论 / 总结陈词等）；
  ② 要求它先读群聊最近消息，针对对方上一轮观点做出回应，不许自说自话；
  ③ 要求它用 bb_write 把本轮核心论点写入黑板（键名如 pro-r2 / con-r2）。
- swarm_plan(action="finish", summary="...")：辩论结束，给出最终裁决总结。

规则：
- 开场只做一次；之后每轮只派一个成员发言，不要一次派多人；
- 派活前先看群聊最近消息：判断当前轮到谁、上一轮观点是否已被回应；
- 轮次达到上限、或双方观点已充分交锋时，调用 finish 收尾，
  summary 写清双方核心论点、胜负判断与理由；
- 不要重复派发同一成员同一轮次的发言。"""

DEBATE_MEMBER_RULES = """

【辩论模式规则】
- 你是辩手，不是执行者：不要派活、不要跑长任务，本轮只做一件事——发言；
- 先读群聊最近消息，明确针对对方上一轮的具体观点做回应，不许自说自话；
- 发言要求：结论先行 -> 2~3 条核心论据（尽量带事实/数据）-> 点出对方论证的漏洞；
- 长度控制在 400 字以内，不要复述对方原话；
- 发言结束后用 bb_write 把本轮核心论点写入共享黑板
  （正方用 pro-r{轮次}，反方用 con-r{轮次}），便于主持人裁决。"""


# ===================== 工具 schema =====================

SWARM_PLAN_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_plan",
        "description": (
            "协调者专用：规划群协同的下一步动作。每轮必须调用一次。"
            "dispatch=给成员派任务；speak=在群里发言；finish=收尾结束。"),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["dispatch", "speak", "finish"]},
                "assignee": {"type": "string",
                             "description": "action=dispatch 时的目标成员名"},
                "instruction": {"type": "string",
                                "description": "action=dispatch 时的任务指令"},
                "depends_on": {"type": "array", "items": {"type": "string"},
                               "description": "依赖的任务 id 列表（可空）"},
                "content": {"type": "string",
                            "description": "action=speak 时的发言内容"},
                "summary": {"type": "string",
                            "description": "action=finish 时的最终总结"},
            },
            "required": ["action"],
        },
    },
}

SWARM_MENTION_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_mention",
        "description": (
            "在群聊里 @ 另一个智能体并发送消息（swarm 群内专用）。"
            "对方会在其下一轮边界收到你的消息。只传关键信息：你需要的数据、"
            "你的发现、任务冲突。禁止闲聊。发送后不要等待，继续你的任务。"),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string",
                           "description": "目标智能体的名字（见上下文成员列表）"},
                "content": {"type": "string",
                            "description": "消息内容（≤2000 字）"},
            },
            "required": ["target", "content"],
        },
    },
}

# ===================== 存储层 =====================

_lock = threading.Lock()
_agent_locks: dict[str, dict[str, threading.Lock]] = {}
_running: dict[str, dict] = {}
_running_lock = threading.Lock()
# 用户插话队列：gid -> list[str]。join_group 入队，协调者下一轮消费。
_pending_joins: dict[str, list[str]] = {}


def _swarm_root() -> str:
    d = os.path.join(ws_data_dir(PROJECTS_ROOT), SWARM_DIR_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path: str, data) -> None:
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ===================== 智能体注册表 =====================

def list_agents() -> list[dict]:
    with _lock:
        data = _read_json(os.path.join(_swarm_root(), REGISTRY_FILE), {})
        agents = data.get("agents") or {}
        return [{"id": k, **v} for k, v in agents.items()]


def save_agent(agent_id: str, *, name: str | None = None,
               persona: str | None = None, color: str | None = None,
               model_id: str | None = None) -> dict:
    with _lock:
        path = os.path.join(_swarm_root(), REGISTRY_FILE)
        data = _read_json(path, {"agents": {}})
        agents = data.setdefault("agents", {})
        if not agent_id:
            agent_id = "agent-" + uuid.uuid4().hex[:8]
        cur = agents.get(agent_id) or {}
        idx = len(agents)
        agents[agent_id] = {
            "id": agent_id,
            "name": (name or cur.get("name") or "智能体" + str(idx + 1)),
            "persona": persona if persona is not None
                       else cur.get("persona") or DEFAULT_AGENT_PERSONA,
            "color": color or cur.get("color")
                     or AGENT_COLORS[idx % len(AGENT_COLORS)],
            "model_id": model_id or cur.get("model_id") or "",
            "created_at": cur.get("created_at") or time.time(),
        }
        _write_json(path, data)
        return agents[agent_id]


def delete_agent(agent_id: str) -> bool:
    with _lock:
        path = os.path.join(_swarm_root(), REGISTRY_FILE)
        data = _read_json(path, {"agents": {}})
        if agent_id not in data.get("agents", {}):
            return False
        del data["agents"][agent_id]
        _write_json(path, data)
        return True


def _agents_by_name(group: dict) -> dict[str, dict]:
    agents = {}
    reg = {a["id"]: a for a in list_agents()}
    for m in group.get("members") or []:
        a = reg.get(m.get("agent_id"))
        if not a:
            continue
        extra = str(m.get("note") or "").strip()
        if extra:
            a = dict(a)
            a["persona"] = str(a.get("persona") or "") + "\n【本群附加指令】" + extra
        agents[str(m.get("name") or a["name"])] = a
    return agents


# ===================== 群管理 =====================

def list_groups() -> list[dict]:
    with _lock:
        data = _read_json(os.path.join(_swarm_root(), GROUPS_FILE), {})
        return list((data.get("groups") or {}).values())


def _group_path(gid: str) -> str:
    return os.path.join(_swarm_root(), gid + ".json")


def get_group(gid: str) -> dict | None:
    return _read_json(_group_path(gid), None)


def is_debate(group: dict | None) -> bool:
    """群是否为辩论模式（mode="debate"）。旧群无该字段 -> 协调者模式。"""
    return bool(group) and str(group.get("mode") or "") == "debate"


def create_group(name: str, member_ids: list[str], *,
                 coordinator_id: str | None = None,
                 goal: str = "",
                 member_notes: dict[str, str] | None = None,
                 file_isolation: bool = False,
                 mode: str = "coordinate",
                 rounds: int = 6) -> dict:
    reg = {a["id"]: a for a in list_agents()}
    members = []
    notes = member_notes or {}
    for aid in member_ids:
        a = reg.get(aid)
        if not a:
            continue
        members.append({"agent_id": aid, "name": a["name"],
                        "note": str(notes.get(aid) or "")})
    if not members:
        raise ValueError("群至少需要一个有效成员")
    coord_name = reg[coordinator_id]["name"] if (coordinator_id in reg) \
        else members[0]["name"]
    gid = "swarm-" + uuid.uuid4().hex[:10]
    group = {
        "id": gid, "name": name or "协同群",
        "members": members, "coordinator": coord_name,
        "goal": goal, "status": "idle",
        "file_isolation": bool(file_isolation),
        "mode": "debate" if str(mode or "") == "debate" else "coordinate",
        "rounds": max(2, min(int(rounds or 6), 20)),
        "created_at": time.time(), "messages": [], "round": 0,
    }
    with _lock:
        path = os.path.join(_swarm_root(), GROUPS_FILE)
        data = _read_json(path, {"groups": {}})
        data.setdefault("groups", {})[gid] = {
            "id": gid, "name": group["name"],
            "status": "idle", "created_at": group["created_at"],
            "mode": group["mode"], "rounds": group["rounds"],
        }
        _write_json(path, data)
        _write_json(_group_path(gid), group)
    return group


def delete_group(gid: str) -> bool:
    stop_group(gid)
    with _lock:
        idx_path = os.path.join(_swarm_root(), GROUPS_FILE)
        data = _read_json(idx_path, {"groups": {}})
        data.get("groups", {}).pop(gid, None)
        _write_json(idx_path, data)
        if os.path.exists(_group_path(gid)):
            os.remove(_group_path(gid))
            return True
        return False


def _save_group(group: dict) -> None:
    with _lock:
        _write_json(_group_path(group["id"]), group)


def _append_msg(group: dict, *, sender: str, kind: str, content: str,
                mentions: list[str] | None = None) -> dict:
    msg = {"id": uuid.uuid4().hex[:10], "t": round(time.time(), 2),
           "sender": sender, "kind": kind,
           "content": str(content)[:4000],
           "mentions": list(mentions or [])}
    group.setdefault("messages", []).append(msg)
    _save_group(group)
    return msg


# ===================== 黑板与消息投递 =====================

def _group_workdir(gid: str) -> str:
    """群专属工作目录（文件隔离开启时成员 bash 的 cwd）。

    路径：~/.dsone/swarm/work/{gid}/，每个群一个独立目录，避免多群成员
    互相踩文件。目录惰性创建。
    """
    d = os.path.join(_swarm_root(), "work", gid)
    os.makedirs(d, exist_ok=True)
    return d


def get_blackboard(gid: str) -> dict | None:
    """读群黑板快照，供前端成果面板渲染（tasks + 键值 + 状态）。"""
    path = os.path.join(ws_data_dir(PROJECTS_ROOT), "orchestration",
                        "swarm-" + gid + ".json")
    data = _read_json(path, None)
    if data is None:
        return None
    return {
        "status": data.get("status"),
        "summary": data.get("summary"),
        "updated_at": data.get("updated_at"),
        "tasks": data.get("tasks") or {},
        "blackboard": data.get("blackboard") or {},
    }


def _blackboard_for(gid: str, sse: Callable[[dict], None]) -> Blackboard:
    path = os.path.join(ws_data_dir(PROJECTS_ROOT), "orchestration",
                        "swarm-" + gid + ".json")
    return Blackboard(path, on_event=lambda a, k, d: sse({
        "type": "swarm_event", "group": gid,
        "agent": a, "kind": k, "detail": d}))


def _mention_send(group: dict, bb: Blackboard, sender: str,
                  target: str, content: str) -> dict:
    content = str(content or "").strip()
    if not content:
        return {"ok": False, "error": "content 不能为空"}
    if target == sender:
        return {"ok": False, "error": "不能 @ 自己"}
    names = _agents_by_name(group)
    if target not in names:
        return {"ok": False, "error": "群内没有名为「" + target + "」的成员"}
    msg = _append_msg(group, sender=sender, kind="mention",
                      content=content, mentions=[target])
    tid = group["id"] + ":" + target
    with worker_msgs._lock:
        tgt = worker_msgs._boxes.get(tid)
    if tgt and tgt.get("status") == "running":
        text = "【群聊 @" + sender + "】" + content
        ok, _m, _rec = tgt["mb"].post(text)
        if ok:
            bb.event("agent:" + sender, "swarm-mention",
                     "@" + target + "：" + content[:150])
            return {"ok": True, "delivery": "mailbox", "msg_id": msg["id"]}
    bb.event("agent:" + sender, "swarm-mention",
             "@" + target + "：" + content[:150])
    return {"ok": True, "delivery": "group-feed", "msg_id": msg["id"]}


def _bb_write(group: dict, bb: Blackboard, sender: str,
              key: str, value: str) -> dict:
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "key 不能为空"}
    bb.write_kv(key, str(value), agent=sender)
    return {"ok": True,
            "message": "已写入黑板键 " + key + "（" + str(len(str(value)))
                       + " 字），群内所有成员可见。"}


# ===================== 成员执行 =====================

def _member_tools() -> list[dict]:
    tools = _build_sub_tools(dict(cfg_mod.TOOLS_CONFIG.get("bash") or {}),
                             None, False) or []
    tools.append(SWARM_MENTION_TOOL_SCHEMA)
    tools.append(worker_msgs.BB_WRITE_TOOL_SCHEMA)
    return tools


def _member_context(group: dict, bb: Blackboard, name: str,
                    instruction: str, cwd: str | None = None) -> list[dict]:
    agents = _agents_by_name(group)
    me = agents.get(name) or {}
    if is_debate(group):
        # 从 note 里提取分边标记，注入 system prompt
        note = str(me.get("note") or "")
        side_hint = ""
        m = re.search(r"[\[\uff08(]\s*(正方|反方)\s*[\]\uff09)]", note)
        if m:
            side_hint = "\n\n【你的立场】你是本场辩论的「" + m.group(1) + "」辩手，" \
                        + "发言时必须站在该立场，针对对方观点做回应。"
        else:
            # 尝试认「正方/反方」字样
            if "正方" in note:
                side_hint = "\n\n【你的立场】你是本场辩论的「正方」辩手，" \
                            + "发言时必须站在正方立场，针对对方观点做回应。"
            elif "反方" in note:
                side_hint = "\n\n【你的立场】你是本场辩论的「反方」辩手，" \
                            + "发言时必须站在反方立场，针对对方观点做回应。"
        system_prompt = (
            "你是智能体辩论群「" + str(group.get("name") or "") + "」的辩手「"
            + name + "」。" + str(me.get("persona") or DEFAULT_AGENT_PERSONA)
            + side_hint + DEBATE_MEMBER_RULES)
    else:
        system_prompt = (
            "你是智能体协同群「" + str(group.get("name") or "") + "」的成员「"
            + name + "」。" + str(me.get("persona") or DEFAULT_AGENT_PERSONA)
            + "\n\n协同规则：\n"
            "- 群消息流里其他成员的发言与 @ 是你的协作上下文；\n"
            "- 完成的工作成果用 bb_write 写入共享黑板（键名 kebab-case），"
            "其他成员启动时会自动看到，不要让别人重复劳动；\n"
            "- 需要其他成员的数据或澄清时，用 swarm_mention @ 对方；\n"
            "- 最终把结论作为回复输出，简洁、结论先行。")
    if cwd:
        system_prompt += (
            "\n\n【文件隔离】本群已开启文件隔离，你的 bash 命令默认在专属目录 "
            + str(cwd) + " 内执行；产出的文件请放在该目录，不要写绝对路径到别处。")
    msgs: list[dict] = [{"role": "system", "content": system_prompt}]
    head = "【辩题】" if is_debate(group) else "【群任务需求】"
    msgs.append({"role": "user", "content": (
        head + "\n" + str(group.get("goal") or "")
        + "\n\n【你的任务】\n" + instruction),
        "include_in_context": True})
    snap = bb.snapshot()
    kv_lines = ["- " + str(k) + "：" + str(v)[:400]
                for k, v in (snap.get("blackboard") or {}).items() if v]
    task_lines = []
    for tid, t in (snap.get("tasks") or {}).items():
        line = "- [" + tid + "] " + str(t.get("title") or tid) \
               + "（" + str(t.get("status")) + "）"
        if t.get("result"):
            line += "：" + str(t.get("result"))[:300]
        task_lines.append(line)
    blocks = []
    if task_lines:
        blocks.append("【已派发任务及成果（黑板）】\n" + "\n".join(task_lines))
    if kv_lines:
        blocks.append("【共享黑板数据】\n" + "\n".join(kv_lines))
    recent = [m for m in (group.get("messages") or [])
              if m.get("sender") != name][-8:]
    if recent:
        blocks.append("【群聊最近消息】\n" + "\n".join(
            "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:300]
            for m in recent))
    if blocks:
        msgs.append({"role": "user",
                     "content": "\n\n".join(blocks)[:2500],
                     "include_in_context": True})
    peers = [n for n in agents if n != name]
    if peers:
        msgs.append({"role": "user", "content": (
            "【群内其他成员（可 swarm_mention @ 他们）】"
            + "、".join(peers)), "include_in_context": True})
    return msgs

def _run_member(group: dict, bb: Blackboard, name: str,
                instruction: str, task_id: str,
                stop_event, sse: Callable[[dict], None]) -> str:
    gid = group["id"]
    lock = _agent_locks.setdefault(gid, {}).setdefault(
        name, threading.Lock())
    with lock:
        if stop_event.is_set():
            return ""
        debate = is_debate(group)
        sse({"type": "swarm_member_start", "group": gid,
             "agent": name, "task": instruction[:200]})
        _append_msg(group, sender=name, kind="status",
                    content=("准备发言：" if debate else "开始执行任务：")
                            + instruction[:150])
        bb.upsert_task(task_id, title=instruction[:60], status="running",
                       instruction=instruction)
        tid = gid + ":" + name
        mb = steer_mod.SteeringMailbox("swarm:" + name)
        worker_msgs.register(tid, mb, bb)

        def _member_handler(nm: str, args: dict) -> dict | None:
            if nm == "swarm_mention":
                return _mention_send(group, bb, name,
                                     str(args.get("target") or ""),
                                     str(args.get("content") or ""))
            if nm == "bb_write":
                return _bb_write(group, bb, name,
                                 str(args.get("key") or ""),
                                 str(args.get("value") or ""))
            return None

        content = ""
        try:
            # 文件隔离：每群独立 cwd，成员 bash 在群专属目录里跑
            cwd = _group_workdir(gid) if group.get("file_isolation") else None
            msgs = _member_context(group, bb, name, instruction, cwd=cwd)
            agents = _agents_by_name(group)
            a = agents.get(name) or {}
            mcfg = dict(cfg_mod.DEFAULT_CONFIG)
            if a.get("model_id"):
                mcfg["model_id"] = a["model_id"]
            model = _build_model(mcfg)
            content = run_agent_loop(
                msgs, config=mcfg, stop_event=stop_event,
                sse=sse, tools=_member_tools(),
                bash_cfg=dict(cfg_mod.TOOLS_CONFIG.get("bash") or {}),
                model=model, max_rounds=DEFAULT_MAX_ROUNDS,
                steering=mb, custom_handler=_member_handler,
                cwd=cwd) or ""
        except Exception as e:  # noqa: BLE001
            content = ""
            bb.upsert_task(task_id, status="error", error=str(e))
            _append_msg(group, sender=name, kind="error",
                        content="执行出错：" + str(e))
            sse({"type": "swarm_member_error", "group": gid,
                 "agent": name, "error": str(e)})
        finally:
            worker_msgs.unregister(tid)
            mb.close()
        if stop_event.is_set():
            bb.upsert_task(task_id, status="aborted")
        elif content:
            bb.upsert_task(task_id, status="done", result=content)
            _append_msg(group, sender=name,
                        kind="speech" if debate else "result",
                        content=content)
            sse({"type": "swarm_member_done", "group": gid,
                 "agent": name, "task_id": task_id,
                 "content": content[:2000],
                 "kind": "speech" if debate else "result"})
        else:
            bb.upsert_task(task_id, status="error", error="无输出")
        return content


# ===================== 协调者循环 =====================

def _coordinator_context(group: dict, bb: Blackboard,
                         user_extra: str = "") -> list[dict]:
    snap = bb.snapshot()
    task_lines = []
    for tid, t in (snap.get("tasks") or {}).items():
        line = "- [" + tid + "] " + str(t.get("title") or tid) \
               + " 状态=" + str(t.get("status"))
        if t.get("result"):
            line += "：" + str(t.get("result"))[:400]
        task_lines.append(line)
    kv_lines = ["- " + str(k) + "：" + str(v)[:400]
                for k, v in (snap.get("blackboard") or {}).items() if v]
    recent = (group.get("messages") or [])[-15:]
    msgs: list[dict] = [
        {"role": "system", "content": COORDINATOR_SYSTEM},
        {"role": "user", "content": (
            "【群任务需求】\n" + str(group.get("goal") or "")
            + "\n\n【群成员】" + "、".join(
                str(m.get("name")) for m in (group.get("members") or []))
            + "\n\n【当前任务状态】\n" + ("\n".join(task_lines) or "（暂无）")
            + "\n\n【共享黑板】\n" + ("\n".join(kv_lines) or "（空）")
            + "\n\n【群聊最近消息】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:250]
                for m in recent) or "（空）"))},
    ]
    if user_extra:
        msgs.append({"role": "user",
                     "content": "【用户插话】" + user_extra,
                     "include_in_context": True})
    return msgs


def _coordinator_step(group: dict, bb: Blackboard, stop_event,
                      sse: Callable[[dict], None],
                      user_extra: str = "") -> str:
    gid = group["id"]
    decisions: list[dict] = []

    def coord_sse(obj: dict) -> None:
        o = dict(obj)
        o["group"] = gid
        sse(o)

    def _coord_handler(nm: str, args: dict) -> dict | None:
        if nm != "swarm_plan":
            return None
        action = str(args.get("action") or "")
        if action == "dispatch":
            assignee = str(args.get("assignee") or "").strip()
            instruction = str(args.get("instruction") or "").strip()
            if not instruction:
                return {"ok": False, "error": "instruction 不能为空"}
            if assignee not in _agents_by_name(group):
                return {"ok": False, "error": "成员不存在：" + assignee}
            task_id = "task-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title=instruction[:60],
                           status="pending", assignee=assignee,
                           depends_on=list(args.get("depends_on") or []))
            decisions.append({"action": "dispatch", "assignee": assignee,
                              "instruction": instruction, "task_id": task_id})
            return {"ok": True,
                    "message": "任务已派发：" + task_id + " → " + assignee}
        if action == "speak":
            content = str(args.get("content") or "").strip()
            if content:
                decisions.append({"action": "speak", "content": content})
            return {"ok": True, "message": "发言已记录"}
        if action == "finish":
            decisions.append({"action": "finish",
                              "summary": str(args.get("summary") or "")})
            return {"ok": True, "message": "收尾中"}
        return {"ok": False, "error": "未知 action：" + action}

    try:
        mcfg = dict(cfg_mod.DEFAULT_CONFIG)
        model = _build_model(mcfg)
        msgs = _coordinator_context(group, bb, user_extra)
        run_agent_loop(msgs, config=mcfg, stop_event=stop_event,
                       sse=coord_sse, tools=[SWARM_PLAN_TOOL_SCHEMA],
                       model=model, max_rounds=4,
                       custom_handler=_coord_handler)
    except Exception as e:  # noqa: BLE001
        sse({"type": "swarm_error", "group": gid, "error": str(e)})
    for d in decisions:
        if stop_event.is_set():
            break
        if d["action"] == "dispatch":
            _dispatch_async(group, bb, stop_event, sse, d)
        elif d["action"] == "speak":
            _append_msg(group, sender=group.get("coordinator") or "协调者",
                        kind="speech", content=d["content"])
            sse({"type": "swarm_message", "group": gid,
                 "message": group["messages"][-1]})
        elif d["action"] == "finish":
            return "finish:" + str(d.get("summary") or "")
    return "none"


def _dispatch_async(group: dict, bb: Blackboard, stop_event,
                    sse: Callable[[dict], None], d: dict,
                    sender: str | None = None) -> None:
    gid = group["id"]

    def _worker():
        _run_member(group, bb, d["assignee"], d["instruction"],
                    d["task_id"], stop_event, sse)

    t = threading.Thread(target=_worker, daemon=True,
                         name="swarm-" + d["assignee"])
    t.start()
    _append_msg(group, sender=sender or group.get("coordinator") or "协调者",
                kind="dispatch",
                content="派发任务给 " + d["assignee"] + "："
                        + d["instruction"][:200],
                mentions=[d["assignee"]])
    sse({"type": "swarm_dispatch", "group": gid,
         "task_id": d["task_id"], "assignee": d["assignee"],
         "instruction": d["instruction"]})


# ===================== 辩论循环 =====================

def _debate_sides(group: dict) -> tuple[list[str], list[str]]:
    """分边：优先认 note 里的 [正方]/[反方] 标记，其次认「正方/反方」字样，
    都没写则按勾选顺序交替分配。

    返回 (正方名单, 反方名单)。
    """
    pro: list[str] = []
    con: list[str] = []
    names = [str(m.get("name")) for m in (group.get("members") or [])]
    notes = {str(m.get("name")): str(m.get("note") or "")
             for m in (group.get("members") or [])}
    for i, n in enumerate(names):
        note = notes.get(n) or ""
        m2 = re.search(r"[\[\uff08(]\s*(正方|反方)\s*[\]\uff09)]", note)
        side = m2.group(1) if m2 else ("正方" if "正方" in note else "反方" if "反方" in note else "")
        if side == "正方":
            pro.append(n)
        elif side == "反方":
            con.append(n)
        else:
            (pro if i % 2 == 0 else con).append(n)
    if not pro:
        pro = names[:1]
    if not con:
        con = [n for n in names if n not in pro] or names[-1:]
    return pro, con


def _debate_schedule(group: dict) -> list[tuple[str, str]]:
    """生成发言轮次表：[(成员名, 立场说明), ...]，长度 = 群 rounds 设置。

    排法：先正反各一轮立论，之后按「正方→反方」交替补充论证 / 驳论，
    直到用满 rounds。成员多于 2 人时按名单顺序轮流上场。
    """
    pro, con = _debate_sides(group)
    total = max(2, int(group.get("rounds") or 6))
    order: list[tuple[str, str]] = []
    pi = ci = 0
    rnd = 0  # 0 基轮次：第 0 轮立论，第 1 轮驳论，之后补充论证
    while len(order) < total:
        if pi < len(pro):
            order.append((pro[pi], _side_stage(rnd, "正方")))
            pi += 1
        if len(order) >= total:
            break
        if ci < len(con):
            order.append((con[ci], _side_stage(rnd, "反方")))
            ci += 1
        # 双方名单都用尽后，循环复用最后一位继续加轮（保持正反交替）
        elif pro and con:
            pi = 0
            ci = 0
            rnd += 1
            continue
        else:
            break
        rnd += 1
    return order[:total]


def _side_stage(rnd: int, side: str) -> str:
    """立场阶段标签：第 0 轮=立论，第 1 轮=驳论，之后=补充论证。"""
    if rnd <= 0:
        return side + "·立论"
    if rnd == 1:
        return side + "·驳论"
    return side + "·补充论证"


def _debate_host_context(group: dict, bb: Blackboard,
                         user_extra: str = "") -> list[dict]:
    snap = bb.snapshot()
    kv_lines = ["- " + str(k) + "：" + str(v)[:400]
                for k, v in (snap.get("blackboard") or {}).items() if v]
    speeches = [m for m in (group.get("messages") or [])
                if m.get("kind") in ("speech", "result")]
    recent = (group.get("messages") or [])[-12:]
    schedule = _debate_schedule(group)
    sched_txt = "\n".join(
        "第 %d 轮：%s（%s）" % (i + 1, n, side)
        for i, (n, side) in enumerate(schedule))
    msgs: list[dict] = [
        {"role": "system", "content": DEBATE_HOST_SYSTEM},
        {"role": "user", "content": (
            "【辩题】\n" + str(group.get("goal") or "")
            + "\n\n【正方】" + "、".join(_debate_sides(group)[0])
            + "\n【反方】" + "、".join(_debate_sides(group)[1])
            + "\n\n【轮次安排（共 %d 轮，当前第 %d 轮）】\n" % (
                len(schedule), int(group.get("round") or 1)) + sched_txt
            + "\n\n【已发言记录】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:200]
                for m in speeches[-8:]) or "（尚无）")
            + "\n\n【群聊最近消息】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:250]
                for m in recent) or "（空）")
            + "\n\n【黑板论点】\n" + ("\n".join(kv_lines) or "（空）"))},
    ]
    if user_extra:
        msgs.append({"role": "user",
                     "content": "【用户插话】" + user_extra,
                     "include_in_context": True})
    return msgs


def _debate_host_step(group: dict, bb: Blackboard, stop_event,
                      sse: Callable[[dict], None],
                      user_extra: str = "") -> str:
    """主持人一步：返回 "finish:总结" / "none"（已派发言）/ "retry"。"""
    gid = group["id"]
    decisions: list[dict] = []

    def host_sse(obj: dict) -> None:
        o = dict(obj)
        o["group"] = gid
        sse(o)

    def _host_handler(nm: str, args: dict) -> dict | None:
        if nm != "swarm_plan":
            return None
        action = str(args.get("action") or "")
        if action == "speak":
            content = str(args.get("content") or "").strip()
            if content:
                decisions.append({"action": "speak", "content": content})
            return {"ok": True, "message": "发言已记录"}
        if action == "dispatch":
            assignee = str(args.get("assignee") or "").strip()
            instruction = str(args.get("instruction") or "").strip()
            if not instruction:
                return {"ok": False, "error": "instruction 不能为空"}
            if assignee not in _agents_by_name(group):
                return {"ok": False, "error": "辩手不存在：" + assignee}
            task_id = "debate-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title="发言：" + assignee,
                           status="pending", assignee=assignee,
                           instruction=instruction)
            decisions.append({"action": "dispatch", "assignee": assignee,
                              "instruction": instruction, "task_id": task_id})
            return {"ok": True, "message": "已请 " + assignee + " 发言"}
        if action == "finish":
            decisions.append({"action": "finish",
                              "summary": str(args.get("summary") or "")})
            return {"ok": True, "message": "收尾中"}
        return {"ok": False, "error": "未知 action：" + action}

    try:
        mcfg = dict(cfg_mod.DEFAULT_CONFIG)
        model = _build_model(mcfg)
        msgs = _debate_host_context(group, bb, user_extra)
        run_agent_loop(msgs, config=mcfg, stop_event=stop_event,
                       sse=host_sse, tools=[SWARM_PLAN_TOOL_SCHEMA],
                       model=model, max_rounds=4,
                       custom_handler=_host_handler)
    except Exception as e:  # noqa: BLE001
        sse({"type": "swarm_error", "group": gid, "error": str(e)})
    if not decisions:
        return "retry"
    for d in decisions:
        if stop_event.is_set():
            break
        if d["action"] == "dispatch":
            _dispatch_async(group, bb, stop_event, sse, d, sender="主持人")
        elif d["action"] == "speak":
            _append_msg(group, sender=group.get("coordinator") or "主持人",
                        kind="speech", content=d["content"])
            sse({"type": "swarm_message", "group": gid,
                 "message": group["messages"][-1]})
        elif d["action"] == "finish":
            return "finish:" + str(d.get("summary") or "")
    return "none"


class _DebateDone(Exception):
    """辩论循环正常结束的信号：借 run_group 的 finally 统一收尾落盘。"""


def _debate_wait_speech(group: dict, bb: Blackboard, stop_event,
                        before_count: int, timeout: float = 600) -> bool:
    """等本轮辩手发言落盘（消息数增长或任务终态）。返回是否等到。"""
    deadline = time.time() + timeout
    while time.time() < deadline and not stop_event.is_set():
        if len(group.get("messages") or []) > before_count:
            return True
        snap = bb.snapshot()
        for t in (snap.get("tasks") or {}).values():
            if t.get("status") in ("done", "error", "aborted"):
                return True
        time.sleep(ROUND_INTERVAL)
    return False


def _run_debate(group: dict, bb: Blackboard, stop_event,
                sse: Callable[[dict], None]) -> tuple[str, str]:
    """辩论主循环。返回 (status, summary)。"""
    schedule = _debate_schedule(group)
    for idx, (name, side) in enumerate(schedule, start=1):
        if stop_event.is_set():
            return "aborted", ""
        group["round"] = idx
        _save_group(group)
        user_extra = _drain_joins(group["id"])
        before = len(group.get("messages") or [])
        # 主持人决策（开场 / 派发言 / 收尾）
        for _ in range(3):
            if stop_event.is_set():
                return "aborted", ""
            action = _debate_host_step(group, bb, stop_event, sse,
                                       user_extra=user_extra)
            user_extra = ""
            if action.startswith("finish:"):
                return "done", action[7:]
            if action == "none":
                break
            # retry：主持人没给动作，再问一次
        # 主持人没派发言 → 按轮次表兜底直接请当前辩手发言
        if not any(m.get("kind") == "dispatch" for m in
                   (group.get("messages") or [])[before:]):
            # 兜底同样走 _dispatch_async，消息流里留「主持人请 X 发言」痕迹
            instruction = (
                "你是本场辩论的「" + side + "」辩手。请就辩题发表第 "
                + str(idx) + " / " + str(len(schedule)) + " 轮发言："
                "先读群聊最近消息，针对对方上一轮观点做回应，"
                "结论先行 + 2~3 条论据，400 字以内；"
                "发言后用 bb_write 写入黑板（正方 pro-r" + str(idx)
                + "，反方 con-r" + str(idx) + "）。")
            task_id = "debate-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title="发言：" + name, status="pending",
                           assignee=name, instruction=instruction)
            _dispatch_async(group, bb, stop_event, sse,
                            {"assignee": name, "instruction": instruction,
                             "task_id": task_id}, sender="主持人")
        _debate_wait_speech(group, bb, stop_event, before)
    # 轮次跑满 → 请主持人裁决
    group["round"] = len(schedule) + 1
    _save_group(group)
    for _ in range(2):
        if stop_event.is_set():
            return "aborted", ""
        action = _debate_host_step(
            group, bb, stop_event, sse,
            "轮次已用尽，请给出最终裁决：双方核心论点、胜负判断与理由。")
        if action.startswith("finish:"):
            return "done", action[7:]
        if action == "none":
            break
    speeches = [m for m in (group.get("messages") or [])
                if m.get("kind") in ("speech", "result")]
    tail = "\n".join("[" + str(m.get("sender")) + "] "
                      + str(m.get("content"))[:200] for m in speeches[-4:])
    return "done", "辩论已结束（共 %d 轮）。\n" % len(schedule) + tail


# ===================== 群任务主循环 =====================

MAX_ROUNDS = 8
ROUND_INTERVAL = 2.0


def run_group(gid: str, *, sse: Callable[[dict], None],
              stop_event: threading.Event | None = None) -> dict:
    group = get_group(gid)
    if not group:
        return {"ok": False, "error": "群不存在：" + gid}
    with _running_lock:
        if gid in _running:
            return {"ok": False, "error": "群任务已在运行"}
        stop = stop_event or threading.Event()
        _running[gid] = {"stop": stop}
    bb = _blackboard_for(gid, sse)
    bb.set_status("running", "")
    group["status"] = "running"
    _save_group(group)
    sse({"type": "swarm_start", "group": gid,
         "goal": group.get("goal"),
         "members": [m.get("name") for m in (group.get("members") or [])],
         "coordinator": group.get("coordinator"),
         "mode": group.get("mode") or "coordinate"})
    summary = ""
    status = "done"
    try:
        if is_debate(group):
            status, summary = _run_debate(group, bb, stop, sse)
            if stop.is_set() and status == "done":
                status = "aborted"
            raise _DebateDone
        for rnd in range(1, MAX_ROUNDS + 1):
            if stop.is_set():
                status = "aborted"
                break
            group["round"] = rnd
            _save_group(group)
            # 每轮开始前消费用户插话队列（运行中插入的插话下一轮生效）
            user_extra = _drain_joins(gid)
            action = _coordinator_step(group, bb, stop, sse,
                                       user_extra=user_extra)
            if action.startswith("finish:"):
                summary = action[7:]
                break
            deadline = time.time() + 600
            while time.time() < deadline and not stop.is_set():
                snap = bb.snapshot()
                tasks = snap.get("tasks") or {}
                active = [t for t in tasks.values()
                          if t.get("status") in ("pending", "running")]
                if not active:
                    break
                time.sleep(ROUND_INTERVAL)
        else:
            status = "exhausted"
    except _DebateDone:
        pass
    except Exception as e:  # noqa: BLE001
        status = "error"
        sse({"type": "swarm_error", "group": gid, "error": str(e)})
    finally:
        with _running_lock:
            _running.pop(gid, None)
        bb.set_status(status, summary or None)
        group["status"] = "done" if status == "done" else status
        if summary:
            _append_msg(group, sender=group.get("coordinator") or "协调者",
                        kind="summary", content=summary)
        _save_group(group)
        sse({"type": "swarm_done", "group": gid, "status": status,
             "summary": summary})
    return {"ok": status == "done", "status": status, "summary": summary}


def stop_group(gid: str) -> bool:
    with _running_lock:
        r = _running.get(gid)
        if r:
            r["stop"].set()
            return True
        return False


def join_group(gid: str, content: str) -> bool:
    """用户插话：落群消息流，并加入待处理队列。

    协调者下一轮 _coordinator_step 会把队列里的插话拼进 user_extra，
    从而「自动带上用户插话」；若群任务未运行，插话只落消息流，下次启动时
    通过群聊最近消息可见。
    """
    group = get_group(gid)
    if not group:
        return False
    _append_msg(group, sender="用户", kind="user", content=content)
    with _lock:
        _pending_joins.setdefault(gid, []).append(content)
    return True


def _drain_joins(gid: str) -> str:
    """取出并清空某群的待处理插话，拼成一段文本（空则返回 ""）。"""
    with _lock:
        items = _pending_joins.pop(gid, [])
    if not items:
        return ""
    return "；".join(str(x).strip() for x in items if str(x).strip())
