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
import random
import re
import threading
import time
import uuid
from typing import Callable

from .orchestrator import Blackboard
from .agent_loop import run_agent_loop, DEFAULT_MAX_ROUNDS
from .agent_tools_exec import _build_sub_tools
from .llm import _build_model, UNFINISHED_ANSWER_PLACEHOLDER
from .workspace import ws_data_dir
from .config import PROJECTS_ROOT
from . import config as cfg_mod
from . import agent_api
from . import worker_msgs
from . import steering as steer_mod

# ===================== 常量与默认值 =====================

SWARM_DIR_NAME = "swarm"
REGISTRY_FILE = "registry.json"
GROUPS_FILE = "groups.json"

# 成员状态机（黑板 members 段）：idle 空闲 / busy 执行中 / blocked 受阻 /
# done 已完成本轮任务 / hand 举手（想发言或需要协调者关注，处理完自动清除）。
MEMBER_STATUS_LABEL = {"idle": "空闲", "busy": "执行中", "blocked": "受阻",
                       "done": "已完成", "hand": "举手"}
MEMBER_STATUS_ENUM = ["idle", "busy", "blocked", "done", "hand"]

AGENT_COLORS = ["#4f8cff", "#ff6b6b", "#51cf66", "#fcc419",
                "#cc5de8", "#20c997", "#ff922b", "#5c7cfa"]

# 「主智能体」：协调者/主持人的默认载体。不指定协调者时，群主默认用它；
# 它不在群成员里时，会自动作为协调者注入（不占成员名额、不参与派活）。
MAIN_AGENT_ID = "agent-main"
MAIN_AGENT_NAME = "主智能体"
MAIN_AGENT_PERSONA = (
    "你是用户的主智能体，也是协同群的协调者/主持人。"
    "发言简洁、结论先行；负责拆解任务、分派给成员并收尾总结。"
)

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
- 协调者不接任务：不要 dispatch 给自己；相同成员相同指令仍在执行时不要重复派；
- 一次最多派发 3 个任务，优先派发当前无依赖、可并行的任务；
- depends_on 用来声明任务依赖：依赖未完成时程序会自动让该任务排队等待，
  前置失败则自动跳过；不要给已存在的任务重复建依赖任务；
- 派活前看【成员状态】与【实时状态】：优先把任务派给「空闲」的成员；
  「执行中」的不重复派；「受阻」的成员要先解决卡住的问题（补数据/调整任务）
  再派新活；任务失败或无输出时，先 dispatch 一段更具体的补救指令；
- 有成员「举手」时，优先回应它：要么派任务给它，要么在群里 speak 回应，
  处理完后该成员的举手会自动清除；
- 成员在群里 @ 你或 @所有人 求助时，及时回应或调整任务（正文 @ 会自动送进
  【群内点名】）；上下文出现【群内点名】时优先处理；
- 尚有 pending/running 任务时禁止 finish；全部完成后再调用 finish，
  summary 写清最终结论、各成员关键成果与遗留待办，不要只写「已完成」。"""

# ===================== 辩论模式（mode="debate"）=====================
# 与协调者模式的区别：主持人不派活，只主持开场 / 轮次推进 / 收尾裁决；
# 成员按轮次轮流发言（正方→反方→…），发言落群消息流 kind="speech"。

DEBATE_HOST_SYSTEM = """你是这个智能体辩论群的主持人（moderator）。你不参与辩论、不表达立场，
负责四件事：开场、全程监控、推进轮次、收尾裁决。

你必须调用 swarm_plan 工具表达下一步动作（每次调用一次）：
- swarm_plan(action="speak", content="...")：开场时宣布辩题、规则与轮次安排。
- swarm_plan(action="dispatch", assignee="成员名", instruction="...")：
  让指定成员发言（推进轮次）。instruction 必须写清：
  ① 该成员本轮的立场（正方立论 / 反方驳论 / 总结陈词等）；
  ② 要求它先读群聊最近消息，针对对方上一轮观点做出回应，不许自说自话。
  instruction 控制在 120 字以内，只写立场与回应要点，不要复制长篇规则；
  黑板只是记录板，不要要求成员往黑板写论点；辩手发言以群消息为准。
- swarm_plan(action="open_floor", content="...")：宣布进入自由发言环节，
  向 @所有人 广播；之后不再受轮次表顺序/次数限制，由你决定点谁与何时收尾；
- swarm_plan(action="finish", summary="...")：辩论结束，给出最终裁决总结。
  summary 开头先点名双方（正方/反方各是谁），再给胜负判断与理由。

铁律：
- 你是主持人，不是辩手：你不在轮次表里，任何情况下都不要 dispatch 给自己；
- 正式轮次中，每轮只把发言权授予「轮次安排」里当前轮的那位辩手，不要派其他成员；
- 进入【自由发言环节】后不再受轮次表顺序限制：按【自由发言】提示安排被 @ 的
  辩手或被点名的辩手发言，允许辩手自由 @ 对方；该环节结束前不要调用 finish；
- 辩手长时间不发言时，用 speak 提醒一次即可，不要替它发言、不要跳过它。

规则：
- 开场只做一次；之后每轮只派一个成员发言，不要一次派多人；
- 派活前先看群聊最近消息：判断当前轮到谁、上一轮观点是否已被回应；
- 派发言前看【成员状态】：优先请「空闲」的辩手发言；辩手「举手」时，
  可临时插入它的发言（speak 说明或 dispatch 请它发言），处理完举手自动清除；
- 轮次达到上限、或双方观点已充分交锋时，调用 finish 收尾，
  summary 写清双方核心论点、胜负判断与理由；
- 不要重复派发同一成员同一轮次的发言。

监控职责（每一步决策前都要过一遍上下文里的实时状态）：
- 上下文会注入【实时状态】：每位辩手的当前状态、最近一条发言摘要、
  待处理的 @ 点名。据此判断现场情况，不要只依赖轮次表；
- 辩手「受阻」：先用 dispatch 给它一段补救指令（补数据/换角度/缩小范围）
  再让它发言；补救一次仍无输出才可跳过它，并 speak 说明；
- 辩手「举手」或 @ 了你：优先回应——dispatch 插入发言或 speak 回应，
  处理完举手自动清除；
- 某位辩手发言明显偏题、空洞或自说自话：下一轮 dispatch 时在 instruction
  里点名要求它回应对方具体观点，必要时 speak 提醒一次；
- 上下文出现【群内点名】时优先处理；不需要调整的，按轮次表继续即可。"""

DEBATE_MEMBER_RULES = """

【辩论模式规则】
- 你是辩手，不是执行者：不要派活、不要跑长任务，本轮只做一件事——发言；
- 先读群聊最近消息，明确针对对方上一轮的具体观点做回应，不许自说自话；
- 发言要求：结论先行 -> 2~3 条核心论据（尽量带事实/数据）-> 点出对方论证的漏洞；
- 长度控制在 400 字以内，不要复述对方原话；
- 回复正文即你的发言全文：必须直接写出论点本身，禁止输出「本轮任务已完成」
  「要点回顾」「已写入黑板」之类任务汇报；不写黑板、不描述计划；
- 输出发言正文的这一轮不要调用任何工具（含查询/状态更新）：先调工具，
  再在下一轮单独输出完整发言；同一轮里「正文 + 工具调用」的正文会被系统撤回；
- 有想主动补充的观点、或需要主持人协调时，用 swarm_status(status="hand") 举手，
  主持人看到后会安排你发言或回应你；
- 主持人宣布自由发言后，可在正文里直接 @ 对方辩手质询/反驳，也可写 @所有人
  向全体发起召集；被 @ 的辩手会被主持人优先考虑安排回应。"""


# ===================== 工具 schema =====================

SWARM_PLAN_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_plan",
        "description": (
            "群协调者/辩论主持人专用：规划下一步动作。每轮必须调用一次。"
            "dispatch=给成员派任务/安排发言；speak=在群里发言；"
            "finish=收尾结束；open_floor=辩论主持人宣布进入自由发言环节"
            "（向 @所有人 广播，之后不再受轮次表顺序限制）。"),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string",
                           "enum": ["dispatch", "speak", "finish",
                                    "open_floor"]},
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

SWARM_STATUS_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_status",
        "description": (
            "更新你在群里的实时状态，供协调者/主持人判断如何行动。"
            "状态含义：idle=空闲可接新任务；busy=正在执行任务；"
            "blocked=受阻（缺数据/缺权限/被依赖卡住，需要协调者处理）；"
            "done=本轮任务已完成；hand=举手（想主动发言、补充观点或请求关注）。"
            "状态变化时调用一次即可，不要每轮重复刷。"),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": MEMBER_STATUS_ENUM,
                           "description": "要切换到的状态"},
                "note": {"type": "string",
                         "description": "可选：一句话说明（如受阻原因/举手目的）"},
            },
            "required": ["status"],
        },
    },
}

SWARM_REQUEST_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_request",
        "description": (
            "智能体接口·对外请求（唯一主动出口）。所有对其他智能体的动作都走这里，"
            "程序会校验类型/目标/权限/顺序，非法调用会被拒绝并返回原因。"
            "type 取值：message=发消息；question=提问（需要对方回答）；"
            "directive=主持人指令（仅主持人，对方必须确认）；"
            "grant_floor=授予发言权（仅主持人）；cancel/pause/resume=控制某成员"
            "（仅主持人）；finish=终局裁决（仅主持人，之后不再接受请求）。"
            "返回 {ok, receipt_id, delivery, reason?}。"),
        "parameters": {
            "type": "object",
            "properties": {
                "type": {"type": "string",
                         "enum": ["message", "question", "directive",
                                  "grant_floor", "cancel", "pause", "resume",
                                  "finish"],
                         "description": "请求类型"},
                "target": {"type": "string",
                           "description": "目标成员名（finish 可留空）"},
                "content": {"type": "string",
                            "description": "消息/指令内容（message/question/directive 必填）"},
                "summary": {"type": "string",
                            "description": "finish 时的裁决总结"},
                "reason": {"type": "string",
                           "description": "cancel/pause 时的原因（可选）"},
            },
            "required": ["type"],
        },
    },
}

SWARM_RECEIVE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_receive",
        "description": (
            "智能体接口·接受外部请求（唯一被动入口）。取收件箱里别人发给你的消息。"
            "程序已自动把 directive / 点名给你的消息注入你的上下文，"
            "本工具用于主动补取可能漏掉的消息。返回消息列表（含 from/type/content）。"),
        "parameters": {
            "type": "object",
            "properties": {
                "unread_only": {"type": "boolean",
                                "description": "true=只取未读（默认）"},
            },
        },
    },
}

SWARM_OBSERVE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_observe",
        "description": (
            "智能体接口·只读观察。返回当前群的整体状况：轮次/阶段/当前发言权/"
            "发言队列/各成员状态与进度。无副作用，随时可调，用于决策前了解全局。"),
        "parameters": {"type": "object", "properties": {}},
    },
}

SWARM_MENTION_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "swarm_mention",
        "description": (
            "在群聊里 @ 另一个智能体并发送消息（swarm 群内专用）。"
            "对方正在运行时会在其下一轮边界收到你的消息；"
            "对方不在运行时，协同群会排队到协调者下一轮决策时送达并转派，"
            "辩论群则落群消息流等主持人看到。只传关键信息：你需要的数据、"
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
# 可重入锁：协同任务无输出时允许同成员同线程内立即补救重试一次
_agent_locks: dict[str, dict[str, threading.RLock]] = {}
_running: dict[str, dict] = {}
_running_lock = threading.Lock()
# 用户插话队列：gid -> list[str]。join_group 入队，协调者下一轮消费。
_pending_joins: dict[str, list[str]] = {}
_pending_mentions: dict[str, list[tuple[str, str]]] = {}
# 每群一个 AgentAPI 实例（接口层：request/receive/observe + 发言权 + 取消令牌）
_agent_apis: dict[str, agent_api.AgentAPI] = {}
# 自由讨论模式：每群每成员的「立即发言」唤醒事件（被 @ / 用户插话时置位）
_free_wakes: dict[str, dict[str, threading.Event]] = {}


def _free_wake(gid: str, name: str) -> None:
    with _lock:
        _free_wakes.setdefault(gid, {}).setdefault(name, threading.Event()).set()


def _free_wake_all(gid: str, exclude: str = "") -> None:
    with _lock:
        for nm, ev in _free_wakes.get(gid, {}).items():
            if nm != exclude:
                ev.set()


class _CompositeStop:
    """组合停止信号：全局 stop + 个人 cancel + pause + 让位检测。

    run_agent_loop 只认 .is_set()，这里把四种信号合成一个：
    - 全局 stop 或 个人 cancel → 永久退出（is_set 恒 True）；
    - pause → 阻塞等待恢复（在 is_set 里 sleep 轮询，不退出）；
    - 让位回调返回 True → 永久退出（发言权已授予他人）。
    """

    def __init__(self, stop, cancel, paused_fn=None, yield_fn=None):
        self._stop = stop
        self._cancel = cancel
        self._paused_fn = paused_fn
        self._yield_fn = yield_fn
        self._yielded = False

    def is_set(self) -> bool:
        if self._stop.is_set() or self._cancel.is_set():
            return True
        if self._yield_fn is not None and not self._yielded:
            try:
                if self._yield_fn():
                    self._yielded = True
                    return True
            except Exception:
                pass
        if self._paused_fn is not None:
            # 暂停：原地等待恢复（最多等 30 分钟，防死锁）
            waited = 0.0
            while self._paused_fn() and not self._stop.is_set() \
                    and not self._cancel.is_set() and waited < 1800:
                time.sleep(0.5)
                waited += 0.5
        return False


def _active_group(gid: str) -> dict | None:
    """优先取运行中的群对象（活引用），否则读盘。"""
    with _running_lock:
        r = _running.get(gid) or {}
    return r.get("group") or get_group(gid)


def _api_message_sink(gid: str, sender: str, target: str,
                      content: str, kind: str = "message") -> dict:
    """AgentAPI.request(message/question) 的落盘回调。

    让「接口层消息」与旧 swarm_mention 走同一条群消息流 + 点名队列，
    避免两套 @ 机制互不连通（群聊里看不到成员互 @、主持人收不到点名）。
    """
    group = _active_group(gid)
    if not group:
        return {"ok": False}
    with _running_lock:
        bb = (_running.get(gid) or {}).get("bb")
    return _mention_send(group, bb, sender, target, content,
                         mention_kind="question" if kind == "question"
                         else "mention")


def get_agent_api(gid: str, bb) -> agent_api.AgentAPI:
    """取（或建）某群的 AgentAPI 实例。bb 变化时重建（群重启场景）。"""
    with _lock:
        api = _agent_apis.get(gid)
        if api is None or api.bb is not bb:
            api = agent_api.AgentAPI(
                get_group(gid) or {"id": gid}, bb,
                on_message=lambda s, t, c, k="message": _api_message_sink(
                    gid, s, t, c, k))
            _agent_apis[gid] = api
        return api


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
    except PermissionError:
        # Windows 下 os.replace 替换瞬间 / 杀软扫描会短暂独占文件，
        # 读侧偶发 PermissionError：短暂重试，仍失败按 default 处理不炸线程
        import time as _time
        for _ in range(5):
            _time.sleep(0.05)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                return default
            except PermissionError:
                continue
        return default


def _write_json(path: str, data) -> None:
    # 临时文件名带 pid + 线程 id：多进程/多线程并发写不抢同一个 .tmp；
    # os.replace 在 Windows 上偶发被杀软/索引器独占目标文件，重试兜底
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    import time as _time
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            _time.sleep(0.05 * (attempt + 1))
    else:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# ===================== 智能体注册表 =====================

def list_agents() -> list[dict]:
    with _lock:
        data = _read_json(os.path.join(_swarm_root(), REGISTRY_FILE), {})
        agents = data.get("agents") or {}
        return [{"id": k, **v} for k, v in agents.items()]


def ensure_main_agent() -> dict:
    """确保「主智能体」存在（幂等）；存在则原样返回，不覆盖用户改过的名字/人设。"""
    with _lock:
        path = os.path.join(_swarm_root(), REGISTRY_FILE)
        data = _read_json(path, {"agents": {}})
        agents = data.setdefault("agents", {})
        cur = agents.get(MAIN_AGENT_ID)
        if not cur:
            idx = len(agents)
            cur = {
                "id": MAIN_AGENT_ID,
                "name": MAIN_AGENT_NAME,
                "persona": MAIN_AGENT_PERSONA,
                "color": AGENT_COLORS[idx % len(AGENT_COLORS)],
                "model_id": "",
                "created_at": time.time(),
            }
            agents[MAIN_AGENT_ID] = cur
            _write_json(path, data)
        return dict(cur)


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
    if agent_id == MAIN_AGENT_ID:
        raise ValueError("主智能体是协调者/主持人的默认载体，不能删除")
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
    # 协调者/主持人也是群成员：@ 它、或派活给它时都要能解析到。
    coord = str(group.get("coordinator") or "").strip()
    if coord and coord not in agents:
        ca = reg.get(MAIN_AGENT_ID)
        if ca and str(ca.get("name")) == coord:
            agents[coord] = dict(ca)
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


def is_free(group: dict | None) -> bool:
    """群是否为自由讨论模式（mode="free"）：无主持人、无先后顺序。"""
    return bool(group) and str(group.get("mode") or "") == "free"


# 辩题/补充要求里出现这些说法即自动开启「末尾自由发言 + 自由 @」环节
FREE_SPEECH_KEYWORDS = (
    "自由发言", "自由艾特", "自由@", "自由＠", "自由辩论",
    "交叉质询", "交叉辩论", "互相质询", "自由提问", "自由互辩",
)


def _wants_free_speech(group_or_goal) -> bool:
    """是否启用辩论末尾的自由发言环节。

    显式字段 free_speech 优先；否则按 goal（含前端拼进来的【补充要求】）
    关键词判断，保证手写「最后可以加一个自由发言，自由艾特对方发言」
    这类需求无需额外开关也能生效。
    """
    if isinstance(group_or_goal, dict):
        flag = group_or_goal.get("free_speech")
        if flag is not None and str(flag).strip() != "":
            return bool(flag)
        text = str(group_or_goal.get("goal") or "")
    else:
        text = str(group_or_goal or "")
    return any(k in text for k in FREE_SPEECH_KEYWORDS)


def create_group(name: str, member_ids: list[str], *,
                 coordinator_id: str | None = None,
                 goal: str = "",
                 member_notes: dict[str, str] | None = None,
                 file_isolation: bool = False,
                 mode: str = "coordinate",
                 rounds: int = 6,
                 free_speech: bool | None = None,
                 free_rounds: int | None = None,
                 free_turns: int | None = None,
                 free_interval: float | None = None,
                 max_rounds: int | None = None) -> dict:
    ensure_main_agent()
    reg = {a["id"]: a for a in list_agents()}
    mode = str(mode or "coordinate")
    free_mode = mode == "free"
    # 自由讨论没有主持人/协调者，也不自动注入主智能体：成员完全由用户勾选。
    # 协同/辩论模式：显式指定 > 默认主智能体；主智能体不在勾选成员里时自动注入。
    if free_mode:
        coord_id = ""
        coord_name = ""
    else:
        coord_id = str(coordinator_id or "").strip() or MAIN_AGENT_ID
        if coord_id not in reg:
            coord_id = MAIN_AGENT_ID
        coord_name = reg[coord_id]["name"]
    members = []
    notes = member_notes or {}
    seen = set()
    ordered_ids = ([coord_id] if coord_id and coord_id not in member_ids
                   else []) + [str(x) for x in member_ids]
    for aid in ordered_ids:
        a = reg.get(aid)
        if not a or aid in seen:
            continue
        seen.add(aid)
        members.append({"agent_id": aid, "name": a["name"],
                        "note": str(notes.get(aid) or "")})
    if not members:
        raise ValueError("群至少需要一个有效成员")
    gid = "swarm-" + uuid.uuid4().hex[:10]
    group = {
        "id": gid, "name": name or "协同群",
        "members": members, "coordinator": coord_name,
        "goal": goal, "status": "idle",
        "file_isolation": bool(file_isolation),
        "mode": "free" if free_mode else (
            "debate" if mode == "debate" else "coordinate"),
        "rounds": max(2, min(int(rounds or 6), 20)),
        # 协同作战调度轮次上限（辩论/自由讨论不使用）
        "max_rounds": max(1, min(int(max_rounds or 12), 30)),
        "free_speech": bool(_wants_free_speech(goal)) if free_speech is None
                       else bool(free_speech),
        "free_rounds": max(0, min(int(free_rounds or 0), 8)),
        # 自由讨论：每人最多发言次数 / 发言后的最短间隔（秒）
        "free_turns": max(1, min(int(free_turns or 3), 20)),
        "free_interval": max(0, min(float(free_interval or 3), 60)),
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
    def _on_bb_event(agent: str, kind: str, detail: str) -> None:
        if kind == "member-status":
            # 成员状态变化：拆成结构化事件推给前端（成员徽章实时刷新）
            st, _, note = str(detail).partition("：")
            sse({"type": "member_status", "group": gid,
                 "agent": str(agent).split(":", 1)[-1],
                 "status": st.strip(), "note": note.strip()})
        sse({"type": "swarm_event", "group": gid,
             "agent": agent, "kind": kind, "detail": detail})

    return Blackboard(path, on_event=_on_bb_event)


MENTION_ALL = "所有人"
ALL_MENTION_TOKENS = ("@所有人", "@全体", "@大家", "@all", "@ALL", "@All",
                      "@所有人！", "@所有人，")


def _parse_mentions(group: dict, text: str, exclude: str = "",
                    include_all: bool = False) -> list[str]:
    """从文本里解析 @成员名（长名优先，避免短名前缀误匹配）。

    include_all=True 时额外识别 @所有人/@全体/@all，以 MENTION_ALL 返回。
    """
    names = [str(m.get("name") or "") for m in (group.get("members") or [])]
    txt = str(text or "")
    found: list[str] = []
    if include_all:
        for tok in ALL_MENTION_TOKENS:
            if tok in txt:
                found.append(MENTION_ALL)
                txt = txt.replace(tok, " " * len(tok))
                break
    for n in sorted({n for n in names if n and n != exclude},
                    key=len, reverse=True):
        if "@" + n in txt and n not in found:
            found.append(n)
            txt = txt.replace("@" + n, " " * (len(n) + 1))
    return found


def _broadcast_all(group: dict, sender: str, content: str) -> int:
    """@所有人：向群内其他在跑成员邮箱投递，并给主持人留一条汇总点名。"""
    gid = group["id"]
    host = str(group.get("coordinator") or "").strip()
    text = "【群聊 @所有人 · " + sender + "】" + content
    delivered = 0
    with worker_msgs._lock:
        boxes = dict(worker_msgs._boxes)
    for nm in _agents_by_name(group):
        if nm in (sender, host):
            continue
        tgt = boxes.get(gid + ":" + nm)
        if tgt and tgt.get("status") == "running":
            ok, _m, _rec = tgt["mb"].post(text)
            if ok:
                delivered += 1
    if not is_free(group):
        _pending_mention_push(gid, sender, MENTION_ALL, content)
    return delivered


def _pending_mention_push(gid: str, sender: str, target: str,
                          content: str) -> None:
    with _lock:
        _pending_mentions.setdefault(gid, []).append(
            (sender, target, str(content or "").strip()))


def _mention_send(group: dict, bb: Blackboard | None, sender: str,
                  target: str, content: str, *,
                  mention_kind: str = "mention") -> dict:
    content = str(content or "").strip()
    if not content:
        return {"ok": False, "error": "content 不能为空"}
    if target == sender:
        return {"ok": False, "error": "不能 @ 自己"}
    names = _agents_by_name(group)
    is_all = target == MENTION_ALL
    if not is_all and target not in names:
        return {"ok": False, "error": "群内没有名为「" + target + "」的成员"}
    msg = _append_msg(group, sender=sender, kind=mention_kind,
                      content=content, mentions=[target])
    gid = group["id"]
    # 实时把点名消息推给前端（与刷新后的消息流保持一致）
    with _running_lock:
        sse = (_running.get(gid) or {}).get("sse")
    if sse is not None:
        sse({"type": "swarm_message", "group": gid, "message": msg})
    if is_all:
        n = _broadcast_all(group, sender, content)
        if is_free(group):
            _free_wake_all(gid, exclude=sender)
        if bb is not None:
            bb.event("agent:" + sender, "swarm-mention",
                     "@所有人：" + content[:150])
        return {"ok": True, "delivery": "broadcast", "delivered": n,
                "msg_id": msg["id"]}
    tid = gid + ":" + target
    with worker_msgs._lock:
        tgt = worker_msgs._boxes.get(tid)
    mail_sent = False
    if tgt and tgt.get("status") == "running":
        text = "【群聊 @" + sender + "】" + content
        ok, _m, _rec = tgt["mb"].post(text)
        mail_sent = bool(ok)
    # 无论目标是否在跑都入队：协同群由协调者转派，辩论群由主持人
    # 在【群内点名】里看到并决定是否插话/调整轮次；被点名者启动时
    # _member_context 也会消费属于自己的那一条。
    _pending_mention_push(gid, sender, target, content)
    if is_free(group):
        _free_wake(gid, target)
    if bb is not None:
        bb.event("agent:" + sender, "swarm-mention",
                 "@" + target + "：" + content[:150])
    return {"ok": True,
            "delivery": "mailbox" if mail_sent else "queued",
            "msg_id": msg["id"]}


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

def _member_tools(*, debate: bool = False) -> list[dict]:
    tools = _build_sub_tools(dict(cfg_mod.TOOLS_CONFIG.get("bash") or {}),
                             None, False) or []
    if debate:
        # 辩手只发言：不挂黑板写入与请求/控制类工具，避免把辩论发言
        # 写成「任务已完成、已写入黑板」式汇报。
        tools.append(SWARM_MENTION_TOOL_SCHEMA)
        tools.append(SWARM_STATUS_TOOL_SCHEMA)
        return tools
    # 接口层三件套（request / receive / observe）
    tools.append(SWARM_REQUEST_TOOL_SCHEMA)
    tools.append(SWARM_RECEIVE_TOOL_SCHEMA)
    tools.append(SWARM_OBSERVE_TOOL_SCHEMA)
    tools.append(SWARM_MENTION_TOOL_SCHEMA)
    tools.append(SWARM_STATUS_TOOL_SCHEMA)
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
    elif is_free(group):
        system_prompt = (
            "你是自由讨论群「" + str(group.get("name") or "") + "」的成员「"
            + name + "」。" + str(me.get("persona") or DEFAULT_AGENT_PERSONA)
            + "\n\n自由讨论规则：\n"
            "- 本群没有主持人、没有发言顺序、没有轮次表：所有成员都可以随时发言，"
            "你不需要等谁批准，也不必等轮到自己；\n"
            "- 每次发言前先看群聊最近消息，针对别人的观点回应、补充、质疑或提出新角度，"
            "不要自说自话，也不要把同一观点重复说第二遍；\n"
            "- 回复正文就是你的发言全文：直接写出观点本身（结论先行 + 论据/例子），"
            "禁止输出「本轮任务已完成」「已写入黑板」之类任务汇报；\n"
            "- 想让某位成员接话，直接在正文里写 @对方名字；"
            "想向全场开放提问就写 @所有人，被 @ 的成员会立刻看到并可以马上回应；\n"
            "- 黑板是可选的共享记录板（bb_write），不是发言渠道；"
            "把有价值的资料写上去方便别人引用，但不写也完全不影响发言；\n"
            "- 讨论重在交锋与推进，发言控制在 400 字以内，语气自然、像群聊。")
    else:
        system_prompt = (
            "你是智能体协同群「" + str(group.get("name") or "") + "」的成员「"
            + name + "」。" + str(me.get("persona") or DEFAULT_AGENT_PERSONA)
            + "\n\n协同规则：\n"
            "- 群消息流里其他成员的发言与 @ 是你的协作上下文；\n"
            "- 完成的工作成果用 bb_write 写入共享黑板（键名 kebab-case），"
            "其他成员启动时会自动看到，不要让别人重复劳动；\n"
            "- 需要其他成员的数据或澄清时，用 swarm_mention @ 对方；\n"
            "- 用 swarm_status 维护你的实时状态（busy/blocked/done/hand）："
            "开始干活置 busy，卡住置 blocked 并写明原因，"
            "想主动发言或需要协调者关注时置 hand 举手；\n"
            "- 最终把结论作为回复输出，简洁、结论先行。")
    if cwd:
        system_prompt += (
            "\n\n【文件隔离】本群已开启文件隔离，你的 bash 命令默认在专属目录 "
            + str(cwd) + " 内执行；产出的文件请放在该目录，不要写绝对路径到别处。")
    msgs: list[dict] = [{"role": "system", "content": system_prompt}]
    head = ("【辩题】" if is_debate(group) else
            "【讨论议题】" if is_free(group) else "【群任务需求】")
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
    if is_free(group):
        # 自由讨论保留自己说过的话，避免重复论点；只取真正的发言/插话类消息
        recent = [m for m in (group.get("messages") or [])
                  if m.get("kind") in ("speech", "mention", "result", "user")][-10:]
    else:
        recent = [m for m in (group.get("messages") or [])
                  if m.get("sender") != name
                  and m.get("kind") != "status"][-8:]
    if recent:
        blocks.append("【群聊最近消息】\n" + "\n".join(
            "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:300]
            for m in recent))
    if blocks:
        msgs.append({"role": "user",
                     "content": "\n\n".join(blocks)[:2500],
                     "include_in_context": True})
    # 点名投递：只取「点名给自己」的待处理消息，其余留在队列等协调者/主持人
    mine = []
    with _lock:
        items = _pending_mentions.get(group["id"]) or []
        keep = []
        for snd, tgt, cnt in items:
            if tgt == name:
                mine.append((snd, cnt))
            else:
                keep.append((snd, tgt, cnt))
        if mine:
            _pending_mentions[group["id"]] = keep
    if mine:
        txt = "；".join(
            str(snd).strip() + " 在群里点名 @" + name + "：" + str(cnt).strip()
            for snd, cnt in mine if str(cnt).strip())
        msgs.append({"role": "user",
                     "content": "【群内点名】" + txt
                     + "\n（有人 @ 了你，请在本次发言中回应）",
                     "include_in_context": True})
    peers = [n for n in agents if n != name]
    if peers:
        msgs.append({"role": "user", "content": (
            "【群内其他成员（可 swarm_mention @ 他们）】"
            + "、".join(peers)), "include_in_context": True})
    # 成员状态表：让成员知道谁空闲/受阻/举手，协调者据此调度
    status_lines = []
    for pn in agents:
        st = bb.member_status(pn)
        label = MEMBER_STATUS_LABEL.get(str(st.get("status")), "空闲")
        line = "- " + pn + "：" + label
        if st.get("note"):
            line += "（" + str(st.get("note"))[:80] + "）"
        status_lines.append(line)
    if status_lines:
        hint = ("状态变化时用 swarm_status 更新；想主动发言/求助就置 hand 举手"
                if not is_free(group) else
                "状态变化时用 swarm_status 更新；想发言直接发，无需举手或等待")
        msgs.append({"role": "user", "content": (
            "【成员状态】\n" + "\n".join(status_lines) + "\n（" + hint + "）"),
            "include_in_context": True})
    return msgs

def _report_like_text(text: str) -> bool:
    """判断是否为「已完成 / 要点回顾」式任务汇报，而非实质辩论发言。"""
    t = str(text or "").strip()
    if len(t) >= 120:
        return False
    return not t or any(k in t for k in (
        "已完成", "已发出", "已送达", "已写入", "已更新", "要点回顾",
        "任务完成", "发言已", "立论已"))


def _run_member(group: dict, bb: Blackboard, name: str,
                instruction: str, task_id: str,
                stop_event, sse: Callable[[dict], None],
                *, round_idx: int | None = None,
                retry_once: bool = False) -> str:
    gid = group["id"]
    lock = _agent_locks.setdefault(gid, {}).setdefault(
        name, threading.RLock())
    orig_stop = stop_event
    with lock:
        if stop_event.is_set():
            return ""
        debate = is_debate(group)
        # 自由讨论与辩论一样按「发言」语义落盘：kind=speech、解析正文 @、
        # 状态回空闲，而不是协同模式的任务结果/汇报语义。
        speak_like = debate or is_free(group)
        sse({"type": "swarm_member_start", "group": gid,
             "agent": name, "task": instruction[:200]})
        # 不再落 kind="status"「准备发言：…」：那是程序启动提示，不是成员
        # 发言，落进群消息流会污染后续成员/主持人的上下文并诱发占位式汇报。
        bb.upsert_task(task_id, title=instruction[:60], status="running",
                       instruction=instruction)
        tid = gid + ":" + name
        mb = steer_mod.SteeringMailbox("swarm:" + name)
        worker_msgs.register(tid, mb, bb)
        bb.set_member_status(name, "busy", instruction[:80])
        # 取消/暂停令牌：成员可被主持人/用户随时取消或暂停
        api = get_agent_api(gid, bb)
        tok = api.token(name)
        # 让位检测：仅当轮次已推进（旧轮遗留任务）或同轮发言权明确易主，
        # 才自动让位退出；避免排队中的本轮任务被误杀成空输出。
        stop_event = _CompositeStop(stop_event, tok["cancel"],
                                    lambda: api.is_paused(name),
                                    (lambda: api.is_stale_floor(name, round_idx))
                                    if debate else None)

        def _member_handler(nm: str, args: dict) -> dict | None:
            if nm == "swarm_request":
                return api.request(
                    name, str(args.get("type") or ""),
                    str(args.get("target") or ""),
                    {"content": args.get("content"),
                     "summary": args.get("summary"),
                     "reason": args.get("reason")})
            if nm == "swarm_receive":
                items = api.receive(name,
                                    unread_only=bool(args.get("unread_only",
                                                                     True)))
                if not items:
                    return {"ok": True, "message": "收件箱为空",
                            "items": []}
                return {"ok": True, "items": [
                    {"from": m.get("from"), "type": m.get("type"),
                     "content": str(m.get("content"))[:500]}
                    for m in items]}
            if nm == "swarm_observe":
                return {"ok": True, "state": api.observe()}
            if nm == "swarm_mention":
                # 与 swarm_request(message) 统一走 _mention_send（落群消息流 + 点名队列）
                return _mention_send(group, bb, name,
                                     str(args.get("target") or ""),
                                     str(args.get("content") or ""))
            if nm == "swarm_status":
                st = str(args.get("status") or "").strip()
                if st not in MEMBER_STATUS_ENUM:
                    return {"ok": False, "error": "未知状态：" + st}
                note = str(args.get("note") or "")
                if st == "hand" and debate:
                # 仅辩论模式有主持人插队队列
                    # 举手入插队队列：主持人任意时刻可插入自由发言
                    api.push_hand(name, note)
                    return {"ok": True,
                            "message": "已举手，主持人会尽快安排你的发言"}
                bb.set_member_status(name, st, note)
                return {"ok": True,
                        "message": "状态已更新：" + MEMBER_STATUS_LABEL.get(st, st)}
            if nm == "bb_write":
                return _bb_write(group, bb, name,
                                 str(args.get("key") or ""),
                                 str(args.get("value") or ""))
            return None

        content = ""
        # 工具轮撤回的正文（delta_retract 且 unfinished=False：模型在同一轮
        # 既写了发言全文又调了工具，agent_loop 按通用规则把它当「计划」撤回）。
        tool_retracted: list[str] = []

        def _member_sse(obj: dict) -> None:
            if speak_like and isinstance(obj, dict) \
                    and obj.get("type") == "delta_retract" \
                    and not obj.get("unfinished"):
                txt = str(obj.get("content") or "").strip()
                if txt and txt != UNFINISHED_ANSWER_PLACEHOLDER:
                    tool_retracted.append(txt)
            sse(obj)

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
            rmeta: dict = {}
            content = run_agent_loop(
                msgs, config=mcfg, stop_event=stop_event,
                sse=_member_sse, tools=_member_tools(debate=debate),
                bash_cfg=dict(cfg_mod.TOOLS_CONFIG.get("bash") or {}),
                model=model, max_rounds=DEFAULT_MAX_ROUNDS,
                steering=mb, custom_handler=_member_handler,
                cwd=cwd, result_meta=rmeta) or ""
            # 半成品占位（正文全被挪进思考区）= 实质无输出，
            # 不能当「已发言」，否则辩论轮次表会拿占位话当发言
            if content.strip() == UNFINISHED_ANSWER_PLACEHOLDER:
                content = ""
            # 救回被工具轮误撤回的实质发言：仅当最终回复只是「已完成…」
            # 之类汇报、且被撤回正文明显更长时才采用，不影响半成品撤回策略
            if speak_like and tool_retracted:
                best = max(tool_retracted, key=len)
                if len(best) >= 120 and _report_like_text(content) \
                        and len(best) > len(content) * 2:
                    content = best
        except Exception as e:  # noqa: BLE001
            content = ""
            bb.upsert_task(task_id, status="error", error=str(e))
            err_msg = _append_msg(group, sender=name, kind="error",
                                  content="执行出错：" + str(e))
            sse({"type": "swarm_member_error", "group": gid,
                 "agent": name, "error": str(e),
                 "message_id": err_msg["id"]})
        finally:
            worker_msgs.unregister(tid)
            mb.close()
        if api.is_cancelled(name):
            bb.upsert_task(task_id, status="aborted")
            bb.set_member_status(name, "cancelled", "发言/任务被取消")
        elif stop_event.is_set():
            bb.upsert_task(task_id, status="aborted")
            bb.set_member_status(name, "idle", "任务被中止")
        elif content:
            bb.upsert_task(task_id, status="done", result=content)
            if speak_like:
                # 辩论/自由讨论：发言即完成，状态回空闲
                bb.set_member_status(name, "idle", "已发言")
            else:
                bb.set_member_status(name, "done", "任务已完成")
            # 三种模式统一解析正文 @：协同模式据此给协调者送【群内点名】，
            # 辩论/自由讨论还据此安排被 @ 者回应或立即唤醒。
            mentions = _parse_mentions(group, content, exclude=name,
                                       include_all=True)
            _append_msg(group, sender=name,
                        kind="speech" if speak_like else "result",
                        content=content, mentions=mentions)
            free_mode = is_free(group)
            if MENTION_ALL in mentions and not free_mode:
                _pending_mention_push(gid, name, MENTION_ALL,
                                      content[:200])
            for tgt in mentions:
                if tgt != MENTION_ALL:
                    _pending_mention_push(gid, name, tgt, content[:200])
                    if free_mode:
                        _free_wake(gid, tgt)
            if free_mode and MENTION_ALL in mentions:
                _free_wake_all(gid, exclude=name)
            sse({"type": "swarm_member_done", "group": gid,
                 "agent": name, "task_id": task_id,
                 "content": content[:4000],
                 "kind": "speech" if speak_like else "result",
                 "mentions": mentions})
        else:
            # 无输出：辩论模式下给一次静默重试机会（不刷屏「请 @X 发言」）
            retried = False
            same_round = (round_idx is None
                          or api.floor_round is None
                          or api.floor_round == round_idx)
            if debate and not stop_event.is_set() and same_round \
                    and not task_id.endswith("-retry"):
                retried = True
                bb.upsert_task(task_id, status="error", error="无输出，重试中")
                bb.set_member_status(name, "busy", "无输出，重试发言")
                retry_instr = (
                    "你这一轮没有返回正文（可能只输出了思考或工具调用）。"
                    "现在必须直接输出发言全文：结论先行 + 2~3 条论据，"
                    "400 字以内。把观点完整写在回复正文里，"
                    "不要调用工具、不要写黑板、不要只描述你准备做什么。")
                retry_id = task_id + "-retry"
                bb.upsert_task(retry_id, title=instruction[:60],
                               status="pending", assignee=name,
                               instruction=retry_instr)
                _dispatch_async(group, bb, stop_event, sse,
                                {"assignee": name, "instruction": retry_instr,
                                 "task_id": retry_id}, sender="主持人",
                                round_idx=round_idx, silent=True)
            if not retried:
                bb.upsert_task(task_id, status="error", error="无输出")
                bb.set_member_status(name, "blocked", "任务无输出")
                # 协同模式：同线程静默补救一次（不新增任务、不刷派发消息），
                # 避免一次思考预算吃光就让协调者误以为该任务彻底失败。
                if not debate and not is_free(group) and not retry_once \
                        and not orig_stop.is_set() \
                        and not api.is_cancelled(name):
                    retry_instr = (
                        "你上一次没有返回正文（可能只输出了思考或工具调用）。"
                        "现在直接把任务结论与关键依据写在回复正文里，"
                        "不要只描述计划和进度，也不要只调用工具。"
                        + "\n\n【原始任务】\n" + instruction)
                    return _run_member(group, bb, name, retry_instr,
                                       task_id, orig_stop, sse,
                                       round_idx=round_idx, retry_once=True)
        return content


# ===================== 协调者循环 =====================

def _coord_plan_tools(group: dict) -> list[dict]:
    """协同模式不暴露 open_floor（那是辩论主持人动作）。"""
    if is_debate(group):
        return [SWARM_PLAN_TOOL_SCHEMA]
    s = json.loads(json.dumps(SWARM_PLAN_TOOL_SCHEMA))
    fn = s["function"]
    fn["description"] = (
        "群协调者专用：规划下一步动作。每轮必须调用一次。"
        "dispatch=给成员派任务（可声明 depends_on）；speak=在群里发言；"
        "finish=全部任务完成后收尾总结。")
    fn["parameters"]["properties"]["action"]["enum"] = [
        "dispatch", "speak", "finish"]
    return [s]


def _coordinate_live_status(group: dict, bb: Blackboard,
                            mention_extra: str = "") -> str:
    """给协调者的实时现场摘要：成员状态 + 最近产出 + 失败/等待依赖 + 点名。"""
    snap = bb.snapshot()
    tasks = snap.get("tasks") or {}
    recent = [m for m in (group.get("messages") or [])[-24:]
              if m.get("kind") in ("result", "speech", "mention",
                                   "error", "user")]
    last_by_agent: dict[str, str] = {}
    for m in recent:
        last_by_agent[str(m.get("sender"))] = str(m.get("content"))[:100]
    lines = ["【实时状态（每步决策前必看）】"]
    for m in (group.get("members") or []):
        nm = str(m.get("name"))
        st = bb.member_status(nm)
        line = "- " + nm + "：" + MEMBER_STATUS_LABEL.get(
            str(st.get("status")), "空闲")
        if st.get("note"):
            line += "（" + str(st.get("note"))[:60] + "）"
        if nm in last_by_agent:
            line += "｜最近发言：" + last_by_agent[nm].replace("\n", " ")
        lines.append(line)
    bad = ["- " + tid + "（" + str(t.get("status")) + "）："
           + str(t.get("error") or "无输出")
           for tid, t in tasks.items()
           if t.get("status") in ("error", "blocked")]
    if bad:
        lines.append("失败/异常任务：\n" + "\n".join(bad[-6:]))
    waiting = ["- " + tid + " 等待 " + ",".join(str(x) for x in
               (t.get("depends_on") or []))
               for tid, t in tasks.items()
               if t.get("status") == "pending" and t.get("depends_on")]
    if waiting:
        lines.append("排队等待依赖：\n" + "\n".join(waiting[:6]))
    if mention_extra:
        lines.append("待处理点名：" + mention_extra[:300])
    return "\n".join(lines)


def _coordinator_context(group: dict, bb: Blackboard,
                         user_extra: str = "",
                         mention_extra: str = "") -> list[dict]:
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
    recent = [m for m in (group.get("messages") or [])
              if m.get("kind") != "status"][-15:]
    status_lines = []
    for m in (group.get("members") or []):
        nm = str(m.get("name"))
        st = bb.member_status(nm)
        label = MEMBER_STATUS_LABEL.get(str(st.get("status")), "空闲")
        line = "- " + nm + "：" + label
        if st.get("note"):
            line += "（" + str(st.get("note"))[:80] + "）"
        status_lines.append(line)
    msgs: list[dict] = [
        {"role": "system", "content": COORDINATOR_SYSTEM},
        {"role": "user", "content": (
            "【群任务需求】\n" + str(group.get("goal") or "")
            + "\n\n【群成员】" + "、".join(
                str(m.get("name")) for m in (group.get("members") or []))
            + "\n\n【当前任务状态】\n" + ("\n".join(task_lines) or "（暂无）")
            + "\n\n【共享黑板】\n" + ("\n".join(kv_lines) or "（空）")
            + "\n\n【成员状态】\n" + ("\n".join(status_lines) or "（空）")
            + "\n\n【群聊最近消息】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] "
                + str(m.get("content"))[:100 if m.get("kind") == "dispatch"
                                        else 250]
                for m in recent) or "（空）")
            + "\n\n" + _coordinate_live_status(group, bb, mention_extra))},
    ]
    if user_extra:
        msgs.append({"role": "user",
                     "content": "【用户插话】" + user_extra,
                     "include_in_context": True})
    if mention_extra:
        msgs.append({"role": "user",
                     "content": "【群内点名】" + mention_extra
                     + "\n（请决定：派发任务给被点名的成员处理，"
                     "或自行回应后继续）",
                     "include_in_context": True})
    return msgs


def _coordinator_step(group: dict, bb: Blackboard, stop_event,
                      sse: Callable[[dict], None],
                      user_extra: str = "",
                      mention_extra: str = "") -> str:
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
            if assignee == str(group.get("coordinator") or ""):
                return {"ok": False, "error": "协调者不接任务，请派发给群成员"}
            tasks = (bb.snapshot().get("tasks") or {})
            deps = [str(x).strip() for x in (args.get("depends_on") or [])
                    if str(x).strip()]
            missing = [x for x in deps if x not in tasks]
            if missing:
                return {"ok": False,
                        "error": "依赖任务不存在：" + "、".join(missing)}
            # 防重复派发：同一成员相同指令仍在执行时不重复建任务
            for tid, t in tasks.items():
                if t.get("assignee") == assignee \
                        and str(t.get("instruction") or "") == instruction \
                        and t.get("status") in ("pending", "running"):
                    return {"ok": False,
                            "error": "该成员已有相同任务在执行：" + tid}
            task_id = "task-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title=instruction[:60],
                           status="pending", assignee=assignee,
                           depends_on=deps, instruction=instruction)
            decisions.append({"action": "dispatch", "assignee": assignee,
                              "instruction": instruction, "task_id": task_id,
                              "depends_on": deps})
            # 派给举手成员 = 已回应它的举手，清除举手状态
            if bb.member_status(assignee).get("status") == "hand":
                bb.clear_member_hand(assignee)
            return {"ok": True,
                    "message": "任务已派发：" + task_id + " → " + assignee}
        if action == "speak":
            content = str(args.get("content") or "").strip()
            if content:
                decisions.append({"action": "speak", "content": content})
                # speak 里 @ 了举手成员 = 已回应，清除其举手
                for nm in _agents_by_name(group):
                    if ("@" + nm) in content and \
                            bb.member_status(nm).get("status") == "hand":
                        bb.clear_member_hand(nm)
            return {"ok": True, "message": "发言已记录"}
        if action == "finish":
            active = [tid for tid, t in
                      (bb.snapshot().get("tasks") or {}).items()
                      if t.get("status") in ("pending", "running")]
            if active or any(d["action"] == "dispatch" for d in decisions):
                return {"ok": False,
                        "error": "还有未完成/刚派发的任务（"
                                 + "、".join(active[:4])
                                 + "），请等待结果再收尾"}
            summary = str(args.get("summary") or "").strip()
            if not summary:
                return {"ok": False,
                        "error": "finish 必须提供 summary 最终总结"}
            decisions.append({"action": "finish", "summary": summary})
            return {"ok": True, "message": "收尾中"}
        return {"ok": False, "error": "未知 action：" + action}

    try:
        mcfg = dict(cfg_mod.DEFAULT_CONFIG)
        model = _build_model(mcfg)
        msgs = _coordinator_context(group, bb, user_extra,
                                    mention_extra=mention_extra)
        run_agent_loop(msgs, config=mcfg, stop_event=stop_event,
                       sse=coord_sse, tools=_coord_plan_tools(group),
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
            sender = group.get("coordinator") or "协调者"
            mentions = _parse_mentions(group, d["content"], exclude=sender,
                                       include_all=True)
            if MENTION_ALL in mentions:
                _broadcast_all(group, sender, d["content"])
            for target in mentions:
                if target != MENTION_ALL:
                    _pending_mention_push(gid, sender, target, d["content"])
            _append_msg(group, sender=sender, kind="speech",
                        content=d["content"], mentions=mentions)
            sse({"type": "swarm_message", "group": gid,
                 "message": group["messages"][-1]})
        elif d["action"] == "finish":
            active = [tid for tid, t in
                      (bb.snapshot().get("tasks") or {}).items()
                      if t.get("status") in ("pending", "running")]
            if active:
                # 保险：即便 handler 放行，也不允许在任务仍在跑时收尾
                sse({"type": "swarm_message", "group": gid,
                     "message": _append_msg(
                         group, sender="系统", kind="notice",
                         content="尚有未完成任务（" + "、".join(active[:4])
                                 + "），暂缓收尾，等待结果后继续。")})
                continue
            return "finish:" + str(d.get("summary") or "")
    return "none"


def _dispatch_async(group: dict, bb: Blackboard, stop_event,
                    sse: Callable[[dict], None], d: dict,
                    sender: str | None = None, *,
                    round_idx: int | None = None,
                    silent: bool = False) -> None:
    gid = group["id"]
    if not silent:
        if is_debate(group):
            content = "请 @" + d["assignee"] + " 发言。"
            kind = "notice"
        else:
            content = ("派发任务给 @" + d["assignee"] + "："
                       + d["instruction"][:200])
            kind = "dispatch"
        # 先落盘再起线程：主循环的「本轮是否已派发」判据才知道派发已发生
        _append_msg(group, sender=sender or group.get("coordinator") or "协调者",
                    kind=kind, content=content,
                    mentions=[d["assignee"]])
        sse({"type": "swarm_dispatch", "group": gid,
             "task_id": d["task_id"], "assignee": d["assignee"],
             "instruction": d["instruction"]})

    deps = list(d.get("depends_on") or []) \
        if not silent and not (is_debate(group) or is_free(group)) else []
    # 先登记 pending 任务再起线程：带依赖的任务会在 worker 内排队等待，
    # 主循环的「有无活动任务」判据与协调者上下文必须立刻看到它。
    bb.upsert_task(d["task_id"], title=d["instruction"][:60],
                   status="pending", assignee=d["assignee"],
                   instruction=d["instruction"], depends_on=deps)

    def _worker():
        if deps:
            deadline = time.time() + 600
            while not stop_event.is_set():
                tasks = (bb.snapshot().get("tasks") or {})
                states = {x: str((tasks.get(x) or {}).get("status"))
                          for x in deps}
                failed = [x for x, s in states.items()
                          if s in ("error", "aborted")]
                if failed or time.time() >= deadline:
                    reason = ("依赖任务失败：" + "、".join(failed) if failed
                              else "等待依赖超时：" + "、".join(deps))
                    bb.upsert_task(d["task_id"], status="error", error=reason)
                    err = _append_msg(group, sender="系统", kind="error",
                                      content=reason)
                    sse({"type": "swarm_member_error", "group": gid,
                         "agent": d["assignee"], "error": reason,
                         "message_id": err["id"]})
                    return
                if all(s == "done" for s in states.values()):
                    break
                time.sleep(0.3)
            if stop_event.is_set():
                return
        _run_member(group, bb, d["assignee"], d["instruction"],
                    d["task_id"], stop_event, sse, round_idx=round_idx)

    t = threading.Thread(target=_worker, daemon=True,
                         name="swarm-" + d["assignee"])
    t.start()


# ===================== 辩论循环 =====================

def _debate_sides(group: dict) -> tuple[list[str], list[str]]:
    """分边：优先认 note 里的 [正方]/[反方] 标记，其次认「正方/反方」字样，
    都没写则按勾选顺序交替分配。

    返回 (正方名单, 反方名单)。
    """
    pro: list[str] = []
    con: list[str] = []
    host = str(group.get("coordinator") or "").strip()
    names = [str(m.get("name")) for m in (group.get("members") or [])
             if str(m.get("name")) != host]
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


def _debate_live_status(group: dict, bb: Blackboard,
                        mention_extra: str = "") -> str:
    """主持人监控快照：实时成员状态 + 最近发言摘要 + 待处理点名。

    每一步主持人决策前注入，让它基于现场（而非只有轮次表）做判断。
    """
    lines = []
    for m in (group.get("members") or []):
        nm = str(m.get("name"))
        if nm == str(group.get("coordinator") or "").strip():
            continue
        st = bb.member_status(nm)
        label = MEMBER_STATUS_LABEL.get(str(st.get("status")), "空闲")
        last = ""
        for msg in reversed(group.get("messages") or []):
            if msg.get("sender") == nm and msg.get("kind") in (
                    "speech", "result"):
                last = str(msg.get("content") or "").strip()[:120]
                break
        line = "- " + nm + "：" + label
        if st.get("note"):
            line += "（" + str(st.get("note"))[:60] + "）"
        if last:
            line += "；最近发言：" + last
        else:
            line += "；尚未发言"
        lines.append(line)
    out = "\n".join(lines) or "（无辩手）"
    if mention_extra:
        out += "\n【待处理点名】" + mention_extra
    return out


def _debate_host_context(group: dict, bb: Blackboard,
                         user_extra: str = "",
                         mention_extra: str = "") -> list[dict]:
    snap = bb.snapshot()
    kv_lines = ["- " + str(k) + "：" + str(v)[:400]
                for k, v in (snap.get("blackboard") or {}).items() if v]
    host_name = str(group.get("coordinator") or "").strip()
    speeches = [m for m in (group.get("messages") or [])
                if m.get("kind") in ("speech", "result")
                and m.get("sender") != host_name]
    recent = (group.get("messages") or [])[-12:]
    status_lines = []
    for m in (group.get("members") or []):
        nm = str(m.get("name"))
        st = bb.member_status(nm)
        label = MEMBER_STATUS_LABEL.get(str(st.get("status")), "空闲")
        line = "- " + nm + "：" + label
        if st.get("note"):
            line += "（" + str(st.get("note"))[:80] + "）"
        status_lines.append(line)
    schedule = _debate_schedule(group)
    host = str(group.get("coordinator") or "").strip()
    sched_txt = "\n".join(
        "第 %d 轮：%s（%s）" % (i + 1, n, side)
        for i, (n, side) in enumerate(schedule))
    if host:
        sched_txt += "\n（注：「" + host + "」是你（主持人），不在轮次表内，" \
                     + "不要派发发言给它）"
    api = get_agent_api(group["id"], bb)
    stage_txt = ""
    if api.free_stage:
        stage_txt = (
            "\n\n【当前阶段：自由发言环节（由你掌控节奏）】\n"
            "已进入自由发言 + 自由 @ 阶段，不再受轮次表顺序与次数限制。"
            "你根据现场交锋自行决定：接着点谁发言、交叉几轮、是否让被 @ 的"
            "辩手回应、何时认为充分并调用 finish 裁决。dispatch 时"
            "instruction 写明「可自由 @ 对方质询、反驳或补充，300 字以内」。"
            "可以 @所有人 向全体辩手广播召集。")
    msgs: list[dict] = [
        {"role": "system", "content": DEBATE_HOST_SYSTEM},
        {"role": "user", "content": (
            "【辩题】\n" + str(group.get("goal") or "")
            + "\n\n【正方】" + "、".join(_debate_sides(group)[0])
            + "\n【反方】" + "、".join(_debate_sides(group)[1])
            + "\n\n【轮次安排（共 %d 轮，当前第 %d 轮）】\n" % (
                len(schedule), int(group.get("round") or 1)) + sched_txt
            + "\n\n【已发言记录】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:400]
                for m in speeches[-8:]) or "（尚无）")
            + "\n\n【群聊最近消息】\n" + ("\n".join(
                "[" + str(m.get("sender")) + "] " + str(m.get("content"))[:250]
                for m in recent) or "（空）")
            + "\n\n【成员状态】\n" + ("\n".join(status_lines) or "（空）")
            + "\n\n【黑板论点】\n" + ("\n".join(kv_lines) or "（空）")
            + "\n\n【实时状态（监控用：状态/最近发言/待处理点名）】\n"
            + _debate_live_status(group, bb, mention_extra)
            + stage_txt)},
    ]
    if user_extra:
        msgs.append({"role": "user",
                     "content": "【用户插话】" + user_extra,
                     "include_in_context": True})
    if mention_extra:
        msgs.append({"role": "user",
                     "content": "【群内点名】" + mention_extra
                     + "\n（群成员在发言里 @ 了对手或 @所有人；"
                     "自由发言阶段请据此优先安排被 @ 者回应，"
                     "正式轮次不需要调整则按轮次表继续）",
                     "include_in_context": True})
    return msgs


def _debate_host_step(group: dict, bb: Blackboard, stop_event,
                      sse: Callable[[dict], None],
                      user_extra: str = "",
                      mention_extra: str = "",
                      allow_finish: bool = True) -> str:
    """主持人一步：返回 "finish:总结" / "dispatched" / "opened" / "none" / "retry"。"""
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
            if any(d["action"] == "dispatch" for d in decisions):
                return {"ok": False, "error": "每轮只能授予一位辩手发言权"}
            assignee = str(args.get("assignee") or "").strip()
            instruction = str(args.get("instruction") or "").strip()
            if not instruction:
                return {"ok": False, "error": "instruction 不能为空"}
            if assignee not in _agents_by_name(group):
                return {"ok": False, "error": "辩手不存在：" + assignee}
            api = get_agent_api(group["id"], bb)
            if assignee == str(group.get("coordinator") or "").strip():
                return {"ok": False, "error": "主持人不在轮次表内，不能派发给自己"}
            # 发言权校验：正式轮次按队列顺序；自由发言阶段不限顺序
            if not api.free_stage and api._queue:
                expect = api._queue[api._queue_idx].get("name") if \
                    api._queue_idx < len(api._queue) else None
                if expect and assignee != expect:
                    return {"ok": False,
                            "error": "顺序不合法：当前应发言的是「" + expect
                                     + "」，请授予它发言权"}
            task_id = "debate-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title="发言：" + assignee,
                           status="pending", assignee=assignee,
                           instruction=instruction)
            decisions.append({"action": "dispatch", "assignee": assignee,
                              "instruction": instruction, "task_id": task_id})
            if bb.member_status(assignee).get("status") == "hand":
                bb.clear_member_hand(assignee)
            return {"ok": True, "message": "已请 " + assignee + " 发言"}
        if action == "open_floor":
            content = str(args.get("content") or "").strip() \
                or "正式轮次结束，现在进入自由发言环节：请大家自由 @ 对方质询、反驳或补充。"
            get_agent_api(gid, bb).free_stage = True
            decisions.append({"action": "open_floor", "content": content})
            return {"ok": True, "message": "已向 @所有人 宣布自由发言环节"}
        if action == "finish":
            if not allow_finish:
                return {"ok": False,
                        "error": "本群要求最后有自由发言环节：请先 open_floor "
                                 "或 speak @所有人 召集，安排辩手自由交锋后再裁决"}
            decisions.append({"action": "finish",
                              "summary": str(args.get("summary") or "")})
            return {"ok": True, "message": "收尾中"}
        return {"ok": False, "error": "未知 action：" + action}

    try:
        mcfg = dict(cfg_mod.DEFAULT_CONFIG)
        model = _build_model(mcfg)
        msgs = _debate_host_context(group, bb, user_extra,
                                 mention_extra=mention_extra)
        run_agent_loop(msgs, config=mcfg, stop_event=stop_event,
                       sse=host_sse, tools=[SWARM_PLAN_TOOL_SCHEMA],
                       model=model, max_rounds=4,
                       custom_handler=_host_handler)
    except Exception as e:  # noqa: BLE001
        sse({"type": "swarm_error", "group": gid, "error": str(e)})
    if not decisions:
        return "retry"
    dispatched = False
    opened = False
    for d in decisions:
        if stop_event.is_set():
            break
        if d["action"] == "open_floor":
            sender = group.get("coordinator") or "主持人"
            msg = _append_msg(group, sender=sender, kind="mention",
                              content=d["content"], mentions=[MENTION_ALL])
            sse({"type": "swarm_message", "group": gid, "message": msg})
            _broadcast_all(group, sender, d["content"])
            opened = True
        elif d["action"] == "dispatch":
            _dispatch_async(group, bb, stop_event, sse, d, sender="主持人",
                            round_idx=group.get("round"))
            get_agent_api(gid, bb).last_dispatched = d["assignee"]
            dispatched = True
        elif d["action"] == "speak":
            sender = group.get("coordinator") or "主持人"
            mentions = _parse_mentions(group, d["content"], exclude=sender,
                                       include_all=True)
            if MENTION_ALL in mentions:
                _broadcast_all(group, sender, d["content"])
            for nm in mentions:
                if nm == MENTION_ALL:
                    continue
                if bb.member_status(nm).get("status") == "hand":
                    bb.clear_member_hand(nm)
                _pending_mention_push(gid, sender, nm, d["content"])
            _append_msg(group, sender=sender, kind="speech",
                        content=d["content"], mentions=mentions)
            sse({"type": "swarm_message", "group": gid,
                 "message": group["messages"][-1]})
        elif d["action"] == "finish":
            return "finish:" + str(d.get("summary") or "")
    if opened:
        return "opened"
    return "dispatched" if dispatched else "none"


class _DebateDone(Exception):
    """辩论循环正常结束的信号：借 run_group 的 finally 统一收尾落盘。"""


def _debate_wait_speech(group: dict, bb: Blackboard, stop_event,
                        before_count: int, timeout: float = 600, *,
                        speaker: str | None = None) -> bool:
    """等本轮指定辩手的实质发言落盘。返回 True=等到。

    只认「本轮辩手」新增的 kind=speech/result 消息：主持人的插话同样是
    kind=speech，若不限定 sender 会被误当成辩手发言而提前推进轮次。
    """
    deadline = time.time() + timeout
    while time.time() < deadline and not stop_event.is_set():
        new = [m for m in (group.get("messages") or [])[before_count:]
               if m.get("kind") in ("speech", "result")
               and (speaker is None or m.get("sender") == speaker)]
        if new:
            return True
        time.sleep(ROUND_INTERVAL)
    return False


def _debate_insert_speech(group: dict, bb: Blackboard, stop_event,
                          sse: Callable[[dict], None],
                          nm: str, note: str) -> None:
    """给举手辩手插入一段自由发言（主持人未接管时的兜底）。"""
    instruction = ("你是本场辩论的辩手。主持人收到你的举手，"
                   "请插入一段自由发言（补充观点或回应对方），"
                   "结论先行，300 字以内。"
                   "直接把发言全文写在回复里，不要只描述计划。")
    task_id = "debate-hand-" + uuid.uuid4().hex[:6]
    bb.upsert_task(task_id, title="举手发言：" + nm, status="pending",
                   assignee=nm, instruction=instruction)
    _dispatch_async(group, bb, stop_event, sse,
                    {"assignee": nm, "instruction": instruction,
                     "task_id": task_id}, sender="主持人",
                    round_idx=group.get("round"))
    _debate_wait_speech(group, bb, stop_event,
                        len(group.get("messages") or []), speaker=nm)


def _debate_free_speakers(group: dict) -> list[str]:
    """自由发言兜底轮转名单：正反交替，排除主持人。"""
    pro, con = _debate_sides(group)
    out: list[str] = []
    for i in range(max(len(pro), len(con))):
        if i < len(pro) and pro[i] not in out:
            out.append(pro[i])
        if i < len(con) and con[i] not in out:
            out.append(con[i])
    return out or [str(m.get("name")) for m in (group.get("members") or [])
                   if str(m.get("name")) != str(group.get("coordinator") or "")]


def _debate_free_fallback(group: dict, bb: Blackboard, stop_event,
                          sse: Callable[[dict], None],
                          name: str, round_idx: int) -> None:
    """主持人卡住时的自由发言兜底：派一位辩手，允许自由 @ 对方质询。"""
    instruction = (
        "现在是自由发言环节：先读群聊最近消息，自由选择对方任意一位辩手"
        "在正文里直接 @ 它质询、反驳或补充（例如「@某某 …」），"
        "也可回应主持人的提问。结论先行，300 字以内，不要重复已说过的立论，"
        "直接把发言全文写在回复里，不要调用工具。")
    task_id = "debate-free-" + uuid.uuid4().hex[:6]
    bb.upsert_task(task_id, title="自由发言：" + name, status="pending",
                   assignee=name, instruction=instruction)
    api = get_agent_api(group["id"], bb)
    api.set_floor(name, round_idx)
    bb.set_member_status(name, "speaking", "自由发言")
    before = len(group.get("messages") or [])
    _dispatch_async(group, bb, stop_event, sse,
                    {"assignee": name, "instruction": instruction,
                     "task_id": task_id}, sender="主持人",
                    round_idx=round_idx)
    _debate_wait_speech(group, bb, stop_event, before, speaker=name)


def _run_debate(group: dict, bb: Blackboard, stop_event,
                sse: Callable[[dict], None]) -> tuple[str, str]:
    """辩论主循环。返回 (status, summary)。"""
    schedule = _debate_schedule(group)
    # 发言队列灌入 AgentAPI：顺序由程序维护，主持人只能授予「当前应发言者」
    api = get_agent_api(group["id"], bb)
    api.set_queue([{"name": n, "side": side} for n, side in schedule])
    for idx, (name, side) in enumerate(schedule, start=1):
        if stop_event.is_set():
            return "aborted", ""
        # 轮前监控：上一轮发言后攒下的举手 → 先给主持人插话机会（最多 1 人）
        hands = api.drain_hands()
        if hands and not stop_event.is_set():
            nm, note = hands[0]
            group["round"] = idx  # 插入发言不占正式轮次编号
            _save_group(group)
            action = _debate_host_step(
                group, bb, stop_event, sse,
                user_extra="有辩手举手：" + nm
                + ("（" + note + "）" if note else "")
                + "。请决定是否插入它的发言（dispatch 请其发言，"
                  "或 speak 回应）；不需要则忽略，按轮次表继续。")
            if action.startswith("finish:"):
                return "done", action[7:]
            if action not in ("dispatched", "opened") and \
                    bb.member_status(nm).get("status") == "hand":
                _debate_insert_speech(group, bb, stop_event, sse, nm, note)
        group["round"] = idx
        _save_group(group)
        user_extra = _drain_joins(group["id"])
        mention_extra = _drain_mentions(group["id"])
        before = len(group.get("messages") or [])
        # 程序强制：本轮发言权授予队列里的当前辩手（绑定轮次，避免滞后/误让位）
        api.set_floor(name, idx)
        bb.set_member_status(name, "speaking", "轮到发言")
        # 主持人决策（开场 / 派发言 / 收尾）
        for _ in range(3):
            if stop_event.is_set():
                return "aborted", ""
            action = _debate_host_step(group, bb, stop_event, sse,
                                       user_extra=user_extra,
                                       mention_extra=mention_extra)
            user_extra = ""
            if action.startswith("finish:"):
                api.finished = True
                for _m in (group.get("members") or []):
                    api.token(str(_m.get("name")))["cancel"].set()
                return "done", action[7:]
            if action == "dispatched":
                break
            # retry：主持人没给动作，再问一次
        # 主持人没派发言 → 按轮次表兜底直接请当前辩手发言
        # 辩论派发落 kind="notice"（前端展示「请 @X 发言」），判据需与之一致。
        if not any(m.get("kind") in ("dispatch", "notice")
                   and name in (m.get("mentions") or [])
                   for m in (group.get("messages") or [])[before:]):
            instruction = (
                "你是本场辩论的「" + side + "」辩手。请就辩题发表第 "
                + str(idx) + " / " + str(len(schedule)) + " 轮发言："
                "先读群聊最近消息，针对对方上一轮观点做回应，"
                "结论先行 + 2~3 条论据，400 字以内；"
                "观点完整写在发言里（黑板只是记录板，不强制写入）。"
                "注意：直接把发言全文写在回复里，不要只说「准备发言」。")
            task_id = "debate-" + uuid.uuid4().hex[:6]
            bb.upsert_task(task_id, title="发言：" + name, status="pending",
                           assignee=name, instruction=instruction)
            _dispatch_async(group, bb, stop_event, sse,
                            {"assignee": name, "instruction": instruction,
                             "task_id": task_id}, sender="主持人",
                            round_idx=idx)
        _debate_wait_speech(group, bb, stop_event, before, speaker=name)
        # 队列仅前进游标；发言权由下一轮轮首 set_floor(name, idx) 明确授予
        api.advance_queue(set_floor=False)
        # 举手处理：本轮发言过程中攒下的举手 → 给主持人插话机会（最多插 1 人）
        hands = api.drain_hands()
        if hands and not stop_event.is_set():
            nm, note = hands[0]
            group["round"] = idx  # 插入发言不占正式轮次编号
            _save_group(group)
            action = _debate_host_step(
                group, bb, stop_event, sse,
                mention_extra=mention_extra,
                user_extra="有辩手举手：" + nm
                + ("（" + note + "）" if note else "")
                + "。请决定是否插入它的发言（dispatch 请其发言，"
                  "或 speak 回应）；不需要则忽略，按轮次表继续。")
            if action.startswith("finish:"):
                return "done", action[7:]
            if action not in ("dispatched", "opened") and \
                    bb.member_status(nm).get("status") == "hand":
                _debate_insert_speech(group, bb, stop_event, sse, nm, note)
    # 轮次跑满 → 自由发言环节（由主持人掌控节奏）→ 裁决
    group["round"] = len(schedule) + 1
    _save_group(group)
    mention_extra = _drain_mentions(group["id"]) or mention_extra
    if _wants_free_speech(group):
        # 代码只提供 open_floor / @所有人 广播与卡住兜底；
        # 何时进入、点谁、交叉几轮、何时裁决全由主持人决定。
        idle = 0
        for step in range(1, 13):
            if stop_event.is_set():
                return "aborted", ""
            api.last_dispatched = None
            if not api.free_stage:
                extra = (
                    "正式轮次已用尽。本群要求最后有「自由发言、自由 @ 对方发言」"
                    "环节：请调用 swarm_plan(action=\"open_floor\")，或在 speak 里"
                    "写 @所有人 向全体宣布进入自由发言；随后由你按现场节奏自由"
                    " dispatch 辩手交叉质询、回应 @，认为交锋充分后再 finish 裁决。"
                    "不要跳过自由发言直接裁决。")
                allow_finish = idle >= 2  # 连续两次坚持跳过才放行
            else:
                extra = (
                    "自由发言环节进行中（第 %d 步）：节奏由你掌控——可按【群内点名】"
                    "优先请被 @ 的辩手回应，或自由点名交叉质询；也可 @所有人 广播。"
                    "交锋充分时调用 finish 给出最终裁决。" % step)
                allow_finish = True
            action = _debate_host_step(
                group, bb, stop_event, sse,
                user_extra=extra, mention_extra=mention_extra,
                allow_finish=allow_finish)
            mention_extra = ""
            if action.startswith("finish:"):
                if not api.free_stage and idle < 2:
                    idle += 1
                    continue
                return "done", action[7:]
            if action in ("opened", "dispatched"):
                idle = 0
                target = api.last_dispatched
                if target:
                    before = len(group.get("messages") or [])
                    _debate_wait_speech(group, bb, stop_event, before,
                                        speaker=target)
                continue
            idle += 1
            if idle >= 3:
                # 主持人连续无有效指令：程序兜底 @所有人 并安排一次自由发言
                gid = group["id"]
                host = group.get("coordinator") or "主持人"
                notice = ("@所有人 正式轮次结束，进入自由发言环节："
                          "请自由 @ 对方辩手质询、反驳或补充。")
                msg = _append_msg(group, sender=host, kind="mention",
                                  content=notice, mentions=[MENTION_ALL])
                sse({"type": "swarm_message", "group": gid, "message": msg})
                _broadcast_all(group, host, notice)
                api.free_stage = True
                speakers = _debate_free_speakers(group)
                picked = speakers[(step - 1) % len(speakers)]
                _debate_free_fallback(group, bb, stop_event, sse,
                                      picked, 1000 + step)
                idle = 0
    else:
        for _ in range(2):
            if stop_event.is_set():
                return "aborted", ""
            action = _debate_host_step(
                group, bb, stop_event, sse,
                user_extra="轮次已用尽，请给出最终裁决：双方核心论点、"
                           "胜负判断与理由。",
                mention_extra=mention_extra)
            if action.startswith("finish:"):
                return "done", action[7:]
            if action == "none":
                break
    # 主持人未在步数内 finish 时，给一个最终裁决机会
    for _ in range(2):
        if stop_event.is_set():
            return "aborted", ""
        action = _debate_host_step(
            group, bb, stop_event, sse,
            user_extra="辩论环节已全部结束，请给出最终裁决：双方核心论点、"
                       "胜负判断与理由。")
        if action.startswith("finish:"):
            return "done", action[7:]
    speeches = [m for m in (group.get("messages") or [])
                if m.get("kind") in ("speech", "result")]
    tail = "\n".join("[" + str(m.get("sender")) + "] "
                      + str(m.get("content"))[:200] for m in speeches[-4:])
    return "done", ("辩论已结束（共 %d 轮%s）。\n" % (
        len(schedule), " + 自由发言" if api.free_stage else "")) + tail


# ===================== 群任务主循环 =====================

MAX_ROUNDS = 12
ROUND_INTERVAL = 2.0

# ===================== 自由讨论循环（无主持人、无先后顺序） =====================

def _free_instruction(group: dict, turn: int, max_turns: int) -> str:
    if turn == 1:
        return (
            "自由讨论开场：就【讨论议题】直接发表你的第一句观点。"
            "结论先行，给出核心理由或具体例子，200~400 字；"
            "可以 @某位成员 邀请回应，也可以 @所有人 抛出全场问题。"
            "直接输出发言全文，不要写「准备发言」「任务已完成」之类汇报。")
    return (
        "自由讨论第 " + str(turn) + " / " + str(max_turns) + " 次发言："
        "先读群聊最近消息，挑一个别人刚提出的具体观点做回应、补充或反驳，"
        "可以 @对方名字 定向交锋，也可以 @所有人 向全场提问；"
        "避免重复自己前面已经说过的论点，200~400 字。"
        "直接输出发言全文，不要写任务汇报，也不要只描述计划。")


def _free_agent_loop(group: dict, bb: Blackboard, name: str,
                     stop_event, sse: Callable[[dict], None]) -> None:
    """单个成员的自发发言循环：没有调度者，各成员独立按自己的节奏发言。

    - 开场随机错峰 0.2~1.8s，避免全员同瞬间开口看不到彼此；
    - 发言后等待 free_interval（0~1s 抖动），若期间被 @ 则立即插话回应；
    - 每人最多 free_turns 次；用户点停止或对该成员 cancel 立即结束。
    """
    gid = group["id"]
    api = get_agent_api(gid, bb)
    tok = api.token(name)
    max_turns = max(1, min(int(group.get("free_turns") or 3), 20))
    interval = max(0.0, min(float(group.get("free_interval")
                                  if group.get("free_interval") is not None
                                  else 3), 60.0))
    with _lock:
        ev = _free_wakes.setdefault(gid, {}).setdefault(
            name, threading.Event())
        ev.clear()
    if stop_event.wait(random.uniform(0.2, 1.8)):
        return
    for turn in range(1, max_turns + 1):
        while api.is_paused(name) and not stop_event.is_set() \
                and not api.is_cancelled(name):
            time.sleep(0.3)
        if stop_event.is_set() or api.is_cancelled(name):
            break
        if turn > 1:
            # 被 @ 立即唤醒，否则等间隔到期；每 0.3s 检查停止/取消
            deadline = time.time() + interval + random.uniform(0.0, 1.0)
            while not stop_event.is_set() and not api.is_cancelled(name):
                if api.is_paused(name):
                    time.sleep(0.3)
                    continue
                if ev.wait(timeout=min(0.3, max(0.0, deadline - time.time()))):
                    ev.clear()
                    break
                if time.time() >= deadline:
                    break
        if stop_event.is_set() or api.is_cancelled(name):
            break
        task_id = "free-" + uuid.uuid4().hex[:8]
        _run_member(group, bb, name,
                    _free_instruction(group, turn, max_turns),
                    task_id, stop_event, sse)
    if not stop_event.is_set() and not api.is_cancelled(name):
        bb.set_member_status(name, "idle", "讨论结束")


def _run_free_discussion(group: dict, bb: Blackboard, stop_event,
                         sse: Callable[[dict], None]) -> tuple[str, str]:
    """启动全员自主发言线程，不设主持人、不设轮次表。"""
    gid = group["id"]
    names = [str(m.get("name") or "") for m in (group.get("members") or [])]
    names = [n for n in names if n]
    with _lock:
        wakes = _free_wakes.setdefault(gid, {})
        for nm in names:
            wakes.setdefault(nm, threading.Event()).clear()
    threads = []
    for nm in names:
        t = threading.Thread(target=_free_agent_loop,
                             args=(group, bb, nm, stop_event, sse),
                             name="swarm-free-" + nm, daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    with _lock:
        _free_wakes.pop(gid, None)
        _pending_mentions.pop(gid, None)
        _pending_joins.pop(gid, None)
    return ("aborted", "") if stop_event.is_set() else ("done", "")


def run_group(gid: str, *, sse: Callable[[dict], None],
              stop_event: threading.Event | None = None) -> dict:
    group = get_group(gid)
    if not group:
        return {"ok": False, "error": "群不存在：" + gid}
    with _running_lock:
        if gid in _running:
            return {"ok": False, "error": "群任务已在运行"}
        stop = stop_event or threading.Event()
        _running[gid] = {"stop": stop, "bb": None, "group": group, "sse": sse}
    bb = _blackboard_for(gid, sse)
    with _running_lock:
        if gid in _running:
            _running[gid]["bb"] = bb
    # 同步 AgentAPI 持有的群快照（成员/主持人可能在上次运行后改过）
    api = get_agent_api(gid, bb)
    api.group = group
    bb.set_status("running", "")
    # 启动时全员置空闲（清掉上一轮的 done/blocked/举手残留）
    for m in (group.get("members") or []):
        bb.set_member_status(str(m.get("name")), "idle", "")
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
        if is_free(group):
            status, summary = _run_free_discussion(group, bb, stop, sse)
            raise _DebateDone
        max_rounds = max(1, min(int(group.get("max_rounds") or MAX_ROUNDS), 30))
        for rnd in range(1, max_rounds + 1):
            if stop.is_set():
                status = "aborted"
                break
            group["round"] = rnd
            _save_group(group)
            # 每轮开始前消费用户插话与群内 @ 点名（下一轮生效）
            user_extra = _drain_joins(gid)
            mention_extra = _drain_mentions(gid)
            action = _coordinator_step(group, bb, stop, sse,
                                       user_extra=user_extra,
                                       mention_extra=mention_extra)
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
        import traceback as _tb
        _tb_str = _tb.format_exc()
        print("[swarm] 群任务异常 gid=%s:\n%s" % (gid, _tb_str),
              flush=True)
        sse({"type": "swarm_error", "group": gid, "error": str(e)})
    finally:
        with _running_lock:
            _running.pop(gid, None)
        bb.set_status(status, summary or None)
        group["status"] = "done" if status == "done" else status
        if summary:
            _append_msg(group, sender=group.get("coordinator") or "协调者",
                        kind="summary", content=summary,
                        mentions=[group.get("coordinator") or "协调者"])
        _save_group(group)
        sse({"type": "swarm_done", "group": gid, "status": status,
             "summary": summary})
    return {"ok": status == "done", "status": status, "summary": summary}


def member_control(gid: str, name: str, action: str) -> dict:
    """用户侧成员控制：pause / resume / cancel。

    走 AgentAPI 的取消/暂停令牌，成员在下一个模型轮次边界生效。
    """
    group = get_group(gid)
    if not group:
        return {"ok": False, "error": "群不存在：" + gid}
    with _running_lock:
        r = _running.get(gid)
    if not r:
        return {"ok": False, "error": "群任务未运行"}
    with _running_lock:
        r2 = _running.get(gid) or {}
    bb = r2.get("bb")
    if bb is None:
        return {"ok": False, "error": "群任务黑板未就绪"}
    api = get_agent_api(gid, bb)
    action = str(action or "").strip()
    if action == "cancel":
        api.token(name)["cancel"].set()
        api.token(name)["pause"].clear()
        return {"ok": True, "action": "cancel"}
    if action == "pause":
        api.token(name)["pause"].set()
        return {"ok": True, "action": "pause"}
    if action == "resume":
        api.token(name)["pause"].clear()
        return {"ok": True, "action": "resume"}
    return {"ok": False, "error": "未知操作：" + action}


def stop_group(gid: str) -> bool:
    with _running_lock:
        r = _running.get(gid)
        if r:
            r["stop"].set()
            return True
        return False


def join_group(gid: str, content: str) -> bool:
    """用户插话：落群消息流，并加入待处理队列。

    协调者/主持人下一轮通过 user_extra 看到插话；插话里的 @成员名 同时
    进 _pending_mentions，以【群内点名】交给协调者/主持人决定转派或插话。
    群任务未运行时，插话与点名留在队列里，下次启动生效。
    """
    group = get_group(gid)
    if not group:
        return False
    mentions = _parse_mentions(group, content, exclude="用户",
                               include_all=True)
    _append_msg(group, sender="用户", kind="user", content=content,
                mentions=mentions)
    if MENTION_ALL in mentions:
        _broadcast_all(group, "用户", content)
    for target in mentions:
        if target != MENTION_ALL:
            _pending_mention_push(gid, "用户", target, content)
    if is_free(group):
        # 自由讨论无协调者消费队列：用户插话直接唤醒对应成员（没点名则唤醒全体）
        if MENTION_ALL in mentions or not mentions:
            _free_wake_all(gid)
        else:
            for target in mentions:
                _free_wake(gid, target)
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


def _drain_mentions(gid: str) -> str:
    """取出并清空某群的待处理 @ 点名（协同群 / 辩论群共用）。

    来自成员 swarm_mention / swarm_request(message)、主持人 speak 或用户
    插话的 @，统一排队到协调者/主持人下一轮决策时以【群内点名】形式送达，
    由其决定转派、插话或调整轮次。
    """
    with _lock:
        items = _pending_mentions.pop(gid, [])
    if not items:
        return ""
    return "；".join(
        str(snd).strip() + " 在群里点名 @" + str(tgt).strip() + "：" + str(cnt).strip()
        for snd, tgt, cnt in items if str(cnt).strip())
