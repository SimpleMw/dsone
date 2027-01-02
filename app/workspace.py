"""
工作空间管理。「工作空间 → 数据目录 → 会话容器 → 会话」三层：
   工作空间本质就是一个**文件夹地址**：
     · 未指定 -> 默认工作空间就是 ~/.dsone/ 本身；
     · 指定了 -> 直接以该文件夹作为工作空间（可以是项目源码目录等任意文件夹）。
   两者统一在工作空间根下建 .dsone/ 数据目录，会话再收进 sessions/ 中间层：
     <root>/.dsone/workspace.json               工作空间元信息
     <root>/.dsone/sessions/<sid>/context.json  每个会话一个文件夹
     <root>/.dsone/sessions/<sid>/agent-history.json
     <root>/.dsone/skills/                      技能（与会话容器平级）
   多这一层的意义：以后在工作空间里加其它模块的数据，直接放 .dsone/ 下即可，
   与会话文件夹互不干扰。dsone 的数据始终聚在这个隐藏目录里，不污染用户自己的
   文件夹；删除外部工作空间时也只删这个 .dsone/，绝不误删用户文件。
   外部工作空间的地址登记在 ~/.dsone/registry.json，供下次启动仍可列出。
   注：旧版把会话直接放在 .dsone/<sid>/，新版只读 sessions/<sid>/，
   旧位置的会话文件夹会保留在磁盘上但不再显示（不做自动迁移）。
   更早的单层结构（~/chat_workspaces/<时间戳>/ 直接放 context.json）已彻底移除，
   代码里只保留上面这一套；旧目录留在磁盘上，不读、不删、不迁移。
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime

from .llm import (UNFINISHED_ANSWER_PLACEHOLDER,
                  content_text)  # 多模态 content 的纯文本抽取（判空 / 标题）
from .config import (SESSIONS_DIRNAME, WS_DATA_DIRNAME, WS_REGISTRY_PATH,
                     PROJECTS_ROOT)


# ---------- 并发落盘：per-folder 锁 ----------
# 同一工作空间可能被多个并发的 /api/chat 同时写（同会话并行任务），
# 必须串行化“读-改-写”整文件的操作，否则后写会覆盖先写、丢失对方消息。
# 锁按 folder 路径分配，不同工作空间互不阻塞。
_folder_locks: dict[str, threading.RLock] = {}
_folder_locks_guard = threading.Lock()

# registry.json 是全局单文件，读-改-写需要独立的一把锁。
_registry_lock = threading.RLock()


def _folder_lock(folder: str) -> threading.RLock:
    """per-folder 可重入锁：读侧与写侧用同一把锁，且允许嵌套调用。"""
    with _folder_locks_guard:
        lock = _folder_locks.get(folder)
        if lock is None:
            lock = threading.RLock()
            _folder_locks[folder] = lock
        return lock


def _merge_messages(existing: list, incoming: list) -> list:
    """
    按 message id 合并两条消息列表（去重，incoming 优先覆盖同 id，existing 补缺）。

    并发落盘的关键：两个并发请求各自只 append 自己这一轮的新消息，
    不能把对方的新消息覆盖掉。合并规则：
      - 先把 existing（磁盘已有）全部放入，保留其顺序；
      - 再用 incoming 覆盖同 id 项、追加 incoming 里 existing 没有的 id。
    这样无论 A/B 谁先落盘，最终磁盘都是两者的并集。
    """
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for m in (existing or []):
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or str(uuid.uuid4())
        by_id[mid] = m
        if mid not in order:
            order.append(mid)
    hints: dict[str, str] = {}
    for m in (incoming or []):
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or str(uuid.uuid4())
        by_id[mid] = m
        if mid not in order:
            order.append(mid)
        # 位置提示：见下方「顺序修正」说明
        if m.get("id") and m.get("_insert_after"):
            hints[str(m["id"])] = str(m["_insert_after"])

    # 顺序修正：前端收到 done 后会自行 persist 一次 messages（只含 user +
    # 最终 assistant）；若它先于后端 finally 落盘，本轮工具轨迹作为「新 id」
    # 默认会被追加到末尾，排到最终答案之后，导致 tool_calls / tool 配对错位。
    # 给最终 assistant 带上 _insert_after=<本轮最后一条轨迹 id>，即可把它
    # 移到轨迹之后。提示只在 merge 时生效，不落盘、不影响并发去重。
    for mid, anchor in hints.items():
        if mid in order and anchor in order and mid != anchor:
            order.remove(mid)
            order.insert(order.index(anchor) + 1, mid)
    return [by_id[i] for i in order]


# ---------- 基础工具 ----------
def assign_message_ids(messages: list) -> list:
    """
    为上下文里每一条消息补齐稳定 id（用于后续引用、定位、差异对比等）。
    - 已有 id 的保留不动；缺失或空值的补一个 uuid。
    - 跳过非 dict 项（如图片等多模态占位，避免误改）。
    直接原地修改并返回同一列表。
    """
    for m in messages:
        if isinstance(m, dict) and not m.get("id"):
            m["id"] = str(uuid.uuid4())
    return messages


def _context_path(folder: str) -> str:
    return os.path.join(folder, "context.json")


# ---------- 对话上下文 ----------
def _read_context_object(folder: str) -> dict | None:
    """读上下文（持同一把 folder 锁，避免读到写了一半的文件）。"""
    with _folder_lock(folder):
        return _read_context_object_unlocked(folder)


def _read_context_object_unlocked(folder: str) -> dict | None:
    """
    读取工作空间的上下文，统一返回对象结构：
        { "session_id": str, "created_at": str, "messages": [...] }
    - 若文件不存在返回 None；
    - 兼容旧版（context.json 直接是消息数组）的情况，自动补上 session_id。
    session_id 用于标识“当前这一轮对话上下文”，归档后新建的文件会换一个新 id。
    """
    cp = _context_path(folder)
    if not os.path.isfile(cp):
        return None
    try:
        with open(cp, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if isinstance(data, list):
        # 旧版兼容：直接是消息数组
        return {
            "session_id": str(uuid.uuid4()),
            "created_at": None,
            "messages": data,
        }
    data.setdefault("session_id", str(uuid.uuid4()))
    data.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
    data.setdefault("messages", [])
    assign_message_ids(data["messages"])  # 保证每条消息都带 id（后续引用/定位用）
    return data


def load_context(folder: str) -> dict | None:
    """返回上下文对象 {session_id, created_at, messages}；不存在时返回 None。"""
    return _read_context_object(folder)


def save_context(folder: str, messages: list, session_id: str | None = None,
                 merge: bool = True) -> None:
    """
    写入对话上下文。结构为 {session_id, created_at, messages}，其中：
      - messages 中每条消息可携带 include_in_context 字段（True/False），
        标记该条是否带入“下次对话的上下文”（即是否发给模型）。
      - session_id 默认沿用当前文件已有的值（保持稳定）；仅在显式传入时替换
        （归档后新建上下文会传入新 id）。

    merge=True（默认，流式对话/任务落盘）：按 message id 与磁盘已有内容**去重合并追加**，
      而非整文件覆盖——这是支持“同会话并行任务”的关键：每个请求只 append 自己这一轮
      的新消息，不会把并发对方的新消息覆盖掉。
    merge=False（覆盖式，如前端主动“写入/清空上下文”）：直接用 incoming 替换磁盘内容。
    """
    with _folder_lock(folder):
        os.makedirs(folder, exist_ok=True)
        obj = _read_context_object(folder)
        if obj is None:
            obj = {
                "session_id": str(uuid.uuid4()),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "messages": [],
            }
        if session_id:
            obj["session_id"] = session_id
        if merge:
            obj["messages"] = _merge_messages(obj.get("messages", []), messages)
        else:
            obj["messages"] = list(messages)
        # 剥离只服务于 merge 顺序修正的内部提示字段，不落盘、也不发给模型
        obj["messages"] = [
            {k: v for k, v in m.items() if k != "_insert_after"}
            if isinstance(m, dict) else m
            for m in obj["messages"]
        ]
        assign_message_ids(obj["messages"])  # 兜底：存盘前补齐 id，避免任何来源缺 id
        obj["updated_at"] = datetime.now().isoformat(timespec="seconds")
        # 原子写：写一半崩溃 / 被并发读到时不会留下半截 JSON 导致整段历史丢失。
        _write_json(_context_path(folder), obj)


def persist_incoming_user(folder: str, messages: list,
                          disk_messages: list | None = None) -> str | None:
    """请求一进来就把本轮新增的 user 消息落盘，返回落盘的 message id。

    为什么只追加这一条、不整批 merge：
      - `messages` 里的 system(id="sys") 是前端拉到的提示词，与磁盘里**冻结的
        L0 版本**内容可能不同；按 id 覆盖会改变前缀、打废 KVMem 缓存。
      - 工具轨迹 / 最终 assistant 由 /api/chat 的 finally 统一落盘，这里提前写
        只会造成顺序错乱。
    因此只取最后一条有内容的 user，且仅当磁盘里没有同 id 时才追加（幂等）。
    这样 bash 跑几分钟、流中途断开甚至进程崩溃，用户问了什么都不会丢。
    """
    if disk_messages is None:
        obj = load_context(folder)
        disk_messages = (obj or {}).get("messages") or []
    disk_ids = {str(m.get("id")) for m in disk_messages
                if isinstance(m, dict) and m.get("id")}
    new_user = next(
        (m for m in reversed(messages)
         if isinstance(m, dict) and m.get("role") == "user"
         and content_text(m.get("content")).strip()), None)
    if not isinstance(new_user, dict) or not new_user.get("id"):
        return None
    mid = str(new_user["id"])
    if mid in disk_ids:
        return None
    to_write: list[dict] = []
    if not disk_messages:
        # 全新会话：磁盘还没有 system。必须把前端带来的 L0 system 一起写在
        # 最前面，否则 finally 再整批 merge 时会把 system 追加到 user 之后，
        # 破坏「system 恒为第一条」的缓存前缀约束。
        to_write = [dict(m) for m in messages
                    if isinstance(m, dict) and m.get("role") == "system"]
    to_write.append(dict(new_user))
    save_context(folder, to_write, merge=True)
    return mid


def archive_context(folder: str) -> tuple[str, str]:
    """
    归档当前会话上下文：
      1) 把当前 context.json 重命名为 context-history-<时间戳>.json
         （并写入 archived / archived_at 标识）；
      2) 在原位置新建一个空的 context.json（新的 session_id），供继续对话使用。
    返回 (新 session_id, 归档文件名)。
    """
    # 归档是「读旧 → 写归档 → 写空」三步事务，必须与 save_context 共用同一把锁，
    # 否则并发写入会被空上下文清掉，历史和归档一起丢失。
    with _folder_lock(folder):
        os.makedirs(folder, exist_ok=True)
        cp = _context_path(folder)
        obj = _read_context_object(folder)
        if obj is None:
            obj = {
                "session_id": str(uuid.uuid4()),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "messages": [],
            }

        # 1) 写归档文件；名字带毫秒 + 随机后缀，避免同一秒两次归档互相覆盖
        ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        hist_name = f"context-history-{ts}-{uuid.uuid4().hex[:6]}.json"
        hist_path = os.path.join(folder, hist_name)
        archived = dict(obj)
        archived["archived"] = True
        archived["archived_at"] = datetime.now().isoformat(timespec="seconds")
        _write_json(hist_path, archived)

        # 2) 在原位置新建空上下文（新 session_id / 记录上一轮归档文件名）
        new_id = str(uuid.uuid4())
        new_obj = {
            "session_id": new_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "messages": [],
            "prev_context": hist_name,
        }
        _write_json(cp, new_obj)
        return new_id, hist_name


# ---------- Agent 痕迹（思考 + 工具调用轨迹） ----------

def _agent_history_path(folder: str) -> str:
    return os.path.join(folder, "agent-history.json")


def load_agent_history(folder: str) -> dict:
    """
    读取 Agent 痕迹。结构：
        {"by_message": {"<assistant消息id>": {"reasoning": str,
                                              "tools": [...],
                                              "diffs": [...],
                                              "end_reason": str}}}
    文件不存在 / 损坏时返回空结构（不抛错，前端按"无痕迹"处理）。
    """
    path = _agent_history_path(folder)
    if not os.path.isfile(path):
        return {"by_message": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and isinstance(obj.get("by_message"), dict):
            return obj
    except (OSError, json.JSONDecodeError):
        pass
    return {"by_message": {}}


def save_agent_history(folder: str, message_id: str, entry: dict) -> None:
    """
    写入 / 更新某条 assistant 消息的 Agent 痕迹。

    entry 支持的部分字段：
        reasoning:  str          模型的思考过程文本（工具轮中产生，全轮合并）
        tools:      list[dict]   工具调用轨迹（含 command / ok / 输出等，全轮）
        rounds:     list[dict]   按轮分组的痕迹 [{round, reasoning, tools}]；
                                 前端据此把每段思考与它产生的那批工具卡片放一起。
                                 旧会话没有该字段时前端退回单块 + 平铺渲染。
        diffs:      list[dict]   本轮 run_bash 造成的文件改动（红绿 diff 回放）
        end_reason: str          completed | max_rounds | stopped
        end_detail: str          end_reason=completed 的细分：answer |
                                 answer_empty | model_error | stopped；
                                 旧会话无该字段时按 end_reason 处理
        context:    dict         上下文压缩事件（summary 分叉 / 兜底裁剪 / 窗口保护），
                                 前端据此在消息上方回放「压缩发生时刻」的提示条
        context_events: list[dict] 同一消息下累加的全部压缩事件（并行子任务各写
                                 一次时不会互相覆盖）；前端优先按它回放
        completion:    dict       本轮结束状态 {truncated, unfinished,
                                 finish_reason, continue_rounds, detail}；以前只走 SSE，
                                 刷新后查不到哪一轮被 max_tokens 截断，现落盘
                                 供回放提示与事后复盘（纯展示，不回喂模型）
        orchestration: dict       orchestrate 编排的黑板快照（goal/status/waves/
                                 summary/blackboard/events）。与 completion 同理：
                                 orch_done 只走 SSE 旁路，刷新后回放面板需要它
                                 还原事件流与互发消息；纯展示，绝不回喂模型。
    同一 message_id 重复写入时合并覆盖（流式中途更新）。rounds 每次都是
    调用方给出的完整快照，整体替换即可，不做逐轮累加。
    context_events 例外：按事件 key 追加去重，保留一轮里发生的每一次压缩。
    """
    if not folder or not message_id:
        return
    try:
        # 持 folder 锁：不同 message_id 的并发写会整文件 replace，
        # 不加锁会互相覆盖丢失对方的痕迹。
        with _folder_lock(folder):
            os.makedirs(folder, exist_ok=True)
            obj = load_agent_history(folder)
            by_message = obj.setdefault("by_message", {})
            cur = by_message.get(message_id) or {}
            for key in ("reasoning", "tools", "rounds", "diffs", "end_reason",
                        "end_detail", "context", "context_events", "completion",
                        "orchestration"):
                val = entry.get(key)
                if val in (None, "", []):
                    continue
                if key == "context_events" and isinstance(val, list):
                    # 一轮里可能发生多次压缩（主 chat + 多个并行子任务），
                    # 按事件 key 追加去重，避免后写覆盖先写、历史只剩最后一条。
                    merged = list(cur.get(key) or [])
                    seen = {str(e.get("key")) for e in merged
                            if isinstance(e, dict) and e.get("key")}
                    for e in val:
                        if not isinstance(e, dict):
                            continue
                        ek = str(e.get("key") or "")
                        if ek and ek in seen:
                            continue
                        merged.append(e)
                        if ek:
                            seen.add(ek)
                    cur[key] = merged
                else:
                    cur[key] = val
            # 思考文本是流式累积的：新片段拼到末尾而不是覆盖
            if entry.get("reasoning_delta"):
                cur["reasoning"] = (cur.get("reasoning") or "") + entry["reasoning_delta"]
            cur["updated_at"] = datetime.now().isoformat(timespec="seconds")
            by_message[message_id] = cur
            obj["updated_at"] = datetime.now().isoformat(timespec="seconds")
            tmp = _agent_history_path(folder) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
            os.replace(tmp, _agent_history_path(folder))  # 原子替换，避免写一半
    except OSError:
        pass  # 痕迹丢失不影响主流程


# ============================================================
# 工作空间（Workspace）= 一个文件夹地址 → 数据目录 → 会话容器 → 会话（Session）
#
# 数据目录：
#   · 未指定文件夹 -> 默认工作空间就是 ~/.dsone/ 本身，数据目录即它；
#   · 指定了文件夹 <root> -> 数据目录为 <root>/.dsone/（与用户自己的文件隔离）。
# 会话容器 = 数据目录里的 sessions/ 一层，专门收会话文件夹；数据目录下其它
# 模块（skills/、settings.json …）与它平级，以后加新模块不会和会话混在一起。
# 会话 = 容器里一个以「当前时间」命名的文件夹：
#   <数据目录>/sessions/<YYYY-MM-DD_HH-MM-SS>/
#     ├── .workspace.json      会话元信息（session_id / name / created_at / updated_at）
#     ├── context.json         对话上下文
#     ├── agent-history.json   Agent 思考 / 工具轨迹
#     └── （会话产出的文件产物也直接落在这里，见 /api/save_product）
# 工作空间登记表 ~/.dsone/registry.json 记录全部工作空间（默认 + 外部），
# 供下次启动仍能列出；删除外部工作空间只删其 .dsone/，绝不碰用户文件。
# 「会话」本质就是一个 folder，因此完全复用 _folder_lock / _merge_messages /
# save_context / load_context / archive_context / load_agent_history /
# save_agent_history，会话 folder 由 ws_sessions_dir / _session_folder 解析。
# 旧版会话直接放在 <数据目录>/<sid>/，新版只读 sessions/<sid>/，不自动迁移。
# ============================================================


def _norm(p: str) -> str:
    """路径归一化（用于比较）：展开 ~ 、转绝对路径、统一大小写。"""
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(p))))
    except Exception:      # noqa: BLE001  # 路径非法时原样返回，交由调用方处理
        return str(p)


def _write_json(path: str, obj) -> None:
    """原子写 JSON：临时文件名带唯一后缀，避免并发写互相踩踏。"""
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def ensure_projects_root() -> None:
    os.makedirs(PROJECTS_ROOT, exist_ok=True)


def is_default_root(root: str) -> bool:
    """是否为默认工作空间（~/.dsone 本身）。"""
    return _norm(root) == _norm(PROJECTS_ROOT)


def ws_data_dir(root: str) -> str:
    """工作空间的数据目录（与用户文件隔离的隐藏层）：
    · 默认工作空间（~/.dsone）-> 数据目录就是它本身；
    · 指定文件夹 <root>      -> <root>/.dsone/。
    会话不直接放在这里，而是在其下的 sessions/ 容器里。
    """
    root = os.path.abspath(root)
    if is_default_root(root):
        return root
    return os.path.join(root, WS_DATA_DIRNAME)


def ws_sessions_dir(root: str) -> str:
    """会话容器：<数据目录>/sessions/。

    所有会话文件夹统一收在这一层；数据目录下的其它模块（skills/、settings.json …）
    与它平级。以后在工作空间里加新模块，直接放数据目录下即可，不会与会话混在一起。
    """
    return os.path.join(ws_data_dir(root), SESSIONS_DIRNAME)


def is_valid_workspace_root(p: str) -> bool:
    """校验接口传进来的工作空间路径是否可用。

    旧版单层结构靠「目录里有没有 .workspace.json」判断，只认时间戳文件夹；
    新体系里工作空间根下面是 .dsone/ 数据目录、根自己没有标记文件，所以改为
    检查数据目录是否已初始化。既放行合法工作空间，也挡住往任意目录写文件。
    """
    if not p or not os.path.isdir(p):
        return False
    root = _project_path(p)
    return os.path.isdir(ws_data_dir(root))


def _trim_path(p: str) -> str:
    """去掉末尾的分隔符（保留盘符形式，如 C:/ -> C:/）。"""
    p = os.path.expanduser(str(p)).strip()
    if len(p) > 3 and p[-1] in "\\/":
        p = p[:-1]
    return p


# ---------- 工作空间级 settings.json（用户自定义沙箱/工具配置） ----------
def workspace_settings_path(root: str) -> str:
    """返回工作空间 settings.json 路径（位于 .dsone/ 数据目录内）。

    默认工作空间 -> ~/.dsone/settings.json；
    外部工作空间 -> <root>/.dsone/settings.json。
    """
    return os.path.join(ws_data_dir(root), "settings.json")


def load_workspace_settings(root: str) -> dict:
    """读取工作空间 .dsone/settings.json（用户级沙箱/工具配置）。

    文件不存在或解析失败时返回 {}，不影响主流程。当前支持字段：
      - additionalDirectories: list[str]  本工作空间额外可写目录（Claude Code 同名语义）
      - allowed_roots: list[str]          旧版同名配置，继续兼容（两者取并集）
    这两个字段都会合并进 permissions.additionalDirectories，目录自动覆盖其子树。
    """
    p = workspace_settings_path(root)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_workspace_settings(root: str, settings: dict) -> None:
    """写入工作空间 .dsone/settings.json（用户级沙箱/工具配置）。

    只持久化 additionalDirectories 与旧名 allowed_roots，其余键忽略，避免误存
    无关字段；未提供的字段保留磁盘原值（前端两块表单分别保存时不会互相清空）。
    非法值（非 dict）由调用方捕获。
    """
    if not isinstance(settings, dict):
        raise ValueError("settings 必须是对象")
    p = workspace_settings_path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    old = load_workspace_settings(root)
    obj: dict = {
        "additionalDirectories": list(old.get("additionalDirectories") or []),
        "allowed_roots": list(old.get("allowed_roots") or []),
    }
    for key in ("additionalDirectories", "allowed_roots"):
        val = settings.get(key)
        if isinstance(val, list):
            obj[key] = [str(r).strip() for r in val if str(r).strip()]
    _write_json(p, obj)


# ---------- 工作空间登记表 ----------
def _read_registry() -> list[dict]:
    """读取登记表 [{path, name, created_at, system_prompt, files}]。"""
    try:
        with open(WS_REGISTRY_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:      # noqa: BLE001  文件不存在 / 损坏 -> 当作空表
        return []
    ws = data.get("workspaces") if isinstance(data, dict) else data
    if not isinstance(ws, list):
        return []
    return [e for e in ws if isinstance(e, dict) and e.get("path")]


def _write_registry(entries: list[dict]) -> None:
    ensure_projects_root()
    _write_json(WS_REGISTRY_PATH, {"workspaces": entries})


def _registry_find(root: str) -> dict | None:
    n = _norm(root)
    for e in _read_registry():
        if _norm(e["path"]) == n:
            return e
    return None


def _registry_upsert(root: str, name: str | None = None,
                     system_prompt=None, files=None) -> dict:
    """登记 / 更新工作空间条目（读-改-写全程持锁，避免并发丢失更新）。"""
    with _registry_lock:
        return _registry_upsert_unlocked(root, name, system_prompt, files)


def _registry_upsert_unlocked(root: str, name: str | None = None,
                              system_prompt=None, files=None) -> dict:
    """_registry_upsert 的无锁实现，调用方必须持有 _registry_lock。

    name / system_prompt / files 传 None 表示保持原值；
    name 传空串表示回落到文件夹名。
    """
    entries = _read_registry()
    n = _norm(root)
    e = None
    for it in entries:
        if _norm(it["path"]) == n:
            e = it
            break
    if e is None:
        e = {
            "path": os.path.abspath(root),
            "name": (name or "").strip() or os.path.basename(root.rstrip("\\/")) or ".dsone",
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        entries.append(e)
    if name is not None:
        e["name"] = name.strip() or os.path.basename(root.rstrip("\\/")) or ".dsone"
    if system_prompt is not None:
        e["system_prompt"] = system_prompt
    if files is not None:
        e["files"] = files
    _write_registry(entries)
    return e


def _registry_remove(root: str) -> None:
    with _registry_lock:
        entries = [e for e in _read_registry() if _norm(e["path"]) != _norm(root)]
        _write_registry(entries)


# ---------- 路径归一化 ----------
def _project_path(pid_or_folder: str) -> str:
    """把「工作空间文件夹地址 / 数据目录路径 / 名字」归一化为工作空间根。

    · 工作空间根（…/myproject）原样返回；
    · 数据目录（…/myproject/.dsone）回退到根（默认容器 ~/.dsone 本身是根，不回退）；
    · 名字 / 未存在的路径：按登记表回查，找不到按原样返回绝对路径（供创建流程用）。
    """
    if not pid_or_folder:
        return ""
    p = _trim_path(pid_or_folder)
    if os.path.basename(p) == WS_DATA_DIRNAME and not is_default_root(p):
        p = os.path.dirname(p)          # 传 .dsone 数据目录时回退到工作空间根
    if os.path.isdir(p):
        return os.path.abspath(p)
    for e in _read_registry():
        r = os.path.abspath(e["path"])
        if e.get("name") == p or os.path.basename(r.rstrip("\\/")) == p:
            return r
    return os.path.abspath(p)


# ---------- 会话文件夹内的元信息 ----------
def _session_meta_path(sf: str) -> str:
    return os.path.join(sf, ".workspace.json")


def _read_session_meta(sf: str) -> dict | None:
    # 持 folder 锁读：与 rename/archive/unarchive 的「读-改-写」共用同一把锁，
    # 避免并发归档/重命名时读到写了一半的元信息（2026-12-30 会话隔离改造）。
    with _folder_lock(sf):
        p = _session_meta_path(sf)
        if not os.path.isfile(p):
            return None
        try:
            with open(p, encoding="utf-8") as f:
                obj = json.load(f)
            return obj if isinstance(obj, dict) else None
        except Exception:      # noqa: BLE001
            return None


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def valid_session_id(sid: str) -> bool:
    """会话 id 必须是单层目录名：禁止路径分隔符、.. 穿越与隐藏文件名。"""
    if not isinstance(sid, str) or not sid or len(sid) > 128:
        return False
    if not _SESSION_ID_RE.fullmatch(sid) or ".." in sid:
        return False
    return os.path.basename(sid) == sid


def _session_folder(root: str, sid: str) -> str:
    # sid 来自 /api/session*、/api/chat 等外部请求；不做校验时
    # "../../victim" 能让 rename 造出标记文件、delete 递归删掉任意目录。
    if not valid_session_id(sid):
        raise ValueError(f"非法会话 id: {sid!r}")
    return os.path.join(ws_sessions_dir(root), sid)


def reveal_path(project_folder: str, sid: str | None = None) -> str | None:
    """返回应在系统文件管理器中打开的目录，并在该目录上唤起资源管理器。

    · 只传 project：打开工作空间根目录；
    · 传 session：打开该会话文件夹（sessions/<sid>），并选中其元数据文件。
    目录不存在时返回 None，不抛异常。
    """
    import subprocess
    import sys
    root = _project_path(project_folder)
    if sid:
        sf = _session_folder(root, sid)   # 非法 sid 会抛 ValueError
        if not os.path.isdir(sf):
            return None
        target, select = sf, os.path.join(sf, ".workspace.json")
    else:
        if not os.path.isdir(root):
            return None
        target, select = root, None
    if sys.platform == "win32":
        if select:
            subprocess.Popen(["explorer", "/select,", select])
        else:
            subprocess.Popen(["explorer", target])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])
    return target


def _is_session_dir(sf: str) -> bool:
    return os.path.isdir(sf) and (os.path.isfile(os.path.join(sf, "context.json"))
                                  or os.path.isfile(_session_meta_path(sf)))


def _iter_session_dirs(root: str) -> list[str]:
    d = ws_sessions_dir(root)
    if not os.path.isdir(d):
        return []
    out = []
    for name in os.listdir(d):
        sf = os.path.join(d, name)
        if _is_session_dir(sf):
            out.append(sf)
    return out


# ---------- 工作空间条目 ----------
def _decorate(root: str) -> dict:
    """合成工作空间条目：登记表信息 + 派生字段。"""
    root = os.path.abspath(root)
    e = _registry_find(root) or {}
    return {
        "path": root,
        "name": e.get("name") or os.path.basename(root.rstrip("\\/")) or ".dsone",
        "external": not is_default_root(root),
        "created_at": e.get("created_at"),
        "updated_at": e.get("updated_at"),
        "system_prompt": e.get("system_prompt", ""),
        "files": e.get("files", []),
        "session_count": len(_iter_session_dirs(root)),
    }


def list_projects() -> list[dict]:
    """列出全部工作空间（默认 + 登记表中的外部），按最近会话活动倒序。"""
    ensure_projects_root()
    items = [_decorate(PROJECTS_ROOT)]
    seen = {_norm(PROJECTS_ROOT)}
    for e in _read_registry():
        r = os.path.abspath(e["path"])
        if _norm(r) in seen or is_default_root(r):
            continue
        if not os.path.isdir(ws_data_dir(r)):
            continue        # 地址已失效（被移走等）则不显示
        items.append(_decorate(r))
        seen.add(_norm(r))
    for it in items:
        sess = list_sessions(it["path"])
        it["last_activity"] = max(
            [s.get("updated_at") or s.get("created_at") or "" for s in sess] or [""])
    items.sort(key=lambda x: x.get("last_activity") or "", reverse=True)
    for it in items:
        it.pop("last_activity", None)
    return items


def create_project(name: str | None = None, root: str | None = None) -> dict:
    """创建 / 打开工作空间。

    root 为空或就是 ~/.dsone -> 默认工作空间（不新建，容器即 ~/.dsone 本身）；
    root 为其它文件夹       -> 以该文件夹为工作空间（不存在则创建），容器为 <root>/.dsone/。
    幂等：重复打开同一地址不会清掉已有会话。
    """
    if root:
        root = os.path.abspath(_trim_path(root))
        if not is_default_root(root) and _norm(ws_data_dir(root)) == _norm(PROJECTS_ROOT):
            raise ValueError("该文件夹的数据目录与默认工作空间（~/.dsone）冲突，请换一个文件夹")
    else:
        root = PROJECTS_ROOT
    os.makedirs(ws_sessions_dir(root), exist_ok=True)
    _registry_upsert(root, name=name)
    return _decorate(root)


def get_project(project_folder: str) -> dict | None:
    """读取工作空间条目（含 path / external / session_count）。容器不存在返回 None。"""
    if not project_folder:
        return None
    root = _project_path(project_folder)
    if not os.path.isdir(ws_data_dir(root)):
        return None
    return _decorate(root)


def update_project(project_folder: str, name: str | None = None,
                   system_prompt=None, files=None) -> dict | None:
    """更新工作空间（名称 / 系统提示词 / 挂载文件清单，存登记表）。None 表示不改动。"""
    root = _project_path(project_folder)
    if not os.path.isdir(ws_data_dir(root)):
        return None
    _registry_upsert(root, name=name, system_prompt=system_prompt, files=files)
    return _decorate(root)


def delete_project(project_folder: str) -> bool:
    """删除工作空间。

    默认工作空间 -> 清空其中全部会话文件夹（保留容器与登记表结构）；
    外部工作空间 -> 只删其 .dsone/ 数据目录，用户自己的文件一律保留，并移出登记表。
    """
    import shutil
    root = _project_path(project_folder)
    data = ws_data_dir(root)
    if is_default_root(root):
        if not os.path.isdir(data):
            return False
        for sf in _iter_session_dirs(root):
            shutil.rmtree(sf, ignore_errors=True)
        _registry_remove(root)
        return True
    if not os.path.isdir(data):
        _registry_remove(root)
        return False
    shutil.rmtree(data, ignore_errors=True)
    _registry_remove(root)
    return True


# ---------- 会话（Session） ----------
def _title_from_messages(obj: dict | None) -> str:
    if not obj:
        return "新会话"
    msgs = obj.get("messages") or []
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user" and content_text(m.get("content")).strip():
            return content_text(m["content"]).strip()[:30]
    return "新会话"


def _display_name(meta: dict | None, obj: dict | None) -> str:
    """会话显示名：显式命名优先；默认占位名「新会话」视为未命名，
    回落为首条用户消息（对标主流产品的会话自动标题）。"""
    raw = (meta or {}).get("name")
    if raw and raw != "新会话":
        return raw
    return _title_from_messages(obj)


def list_sessions(project_folder: str) -> list[dict]:
    """列出工作空间下所有会话（按更新时间倒序）。会话 = 容器里按时间命名的文件夹。"""
    root = _project_path(project_folder)
    items: list[dict] = []
    for sf in _iter_session_dirs(root):
        sid = os.path.basename(sf)
        meta = _read_session_meta(sf) or {}
        obj = _read_context_object(sf)
        # 落盘链路只刷新 context.json 的 updated_at（workspace.py save_context），
        # .workspace.json 的 updated_at 只在建会话/重命名/归档时写。列表必须取两者
        # 最大值，否则刚聊完的会话显示/排序仍是上次改元信息的时间。
        meta_updated = meta.get("updated_at")
        obj_updated = (obj or {}).get("updated_at")
        updated_at = max((x for x in (meta_updated, obj_updated) if x), default=None)
        items.append({
            "id": sid,
            "name": _display_name(meta, obj),
            "project": root,
            "folder": sf,
            "created_at": meta.get("created_at") or (obj or {}).get("created_at"),
            "updated_at": updated_at,
            "archived": bool(meta.get("archived")),
            "summary": meta.get("summary") or "",
            "message_count": len((obj or {}).get("messages") or []),
        })
    items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
    return items


def create_session(project_folder: str, name: str | None = None) -> dict:
    """新建会话：会话容器（sessions/）里建一个以「当前时间」命名的文件夹，
    写入 .workspace.json（会话元信息）与空的 context.json。"""
    root = _project_path(project_folder) if project_folder else PROJECTS_ROOT
    data = ws_sessions_dir(root)
    os.makedirs(data, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    sid = ts
    sf = _session_folder(root, sid)
    i = 1
    # 用 exist_ok=False 做原子的「占位创建」，避免同秒并发新建落到同一目录
    # （exist_ok=True 会让第二个线程静默复用，导致两个会话互相覆盖）。
    while True:
        try:
            os.makedirs(sf, exist_ok=False)
            break
        except FileExistsError:
            i += 1
            sid = f"{ts}_{i}"
            sf = _session_folder(root, sid)
    now = datetime.now().isoformat(timespec="seconds")
    meta = {
        "session_id": sid,
        "name": (name or "").strip() or "新会话",
        "created_at": now,
        "updated_at": now,
    }
    _write_json(_session_meta_path(sf), meta)
    _write_json(os.path.join(sf, "context.json"),
                {"session_id": sid, "created_at": now, "messages": []})
    return {
        "id": sid, "name": meta["name"], "project": root, "folder": sf,
        "created_at": now, "updated_at": now, "message_count": 0,
    }


def get_session(project_folder: str, sid: str) -> dict | None:
    """读取会话（.workspace.json 元信息 + context.json 上下文）。不存在返回 None。"""
    if not valid_session_id(sid):
        return None
    root = _project_path(project_folder)
    sf = _session_folder(root, sid)
    meta = _read_session_meta(sf)
    obj = _read_context_object(sf)
    if meta is None and obj is None:
        return None
    if obj is None:
        obj = {"session_id": sid, "created_at": meta.get("created_at"), "messages": []}
    obj["id"] = sid
    obj["name"] = _display_name(meta, obj)
    obj["project"] = root
    obj["folder"] = sf
    return obj


def rename_session(project_folder: str, sid: str, name: str) -> bool:
    """重命名会话（写入 .workspace.json 的 name 字段）。"""
    if not valid_session_id(sid):
        return False
    root = _project_path(project_folder)
    sf = _session_folder(root, sid)
    # 只允许重命名已存在的会话：否则任意 sid 都能在任意目录造出
    # .workspace.json，进而被 delete_session 当作合法会话递归删除。
    if not _is_session_dir(sf):
        return False
    # 读-改-写整段持 folder 锁：并发重命名/归档时不会互相覆盖元信息。
    with _folder_lock(sf):
        meta = _read_session_meta(sf) or {
            "session_id": sid, "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        meta["name"] = (name or "新会话").strip() or "新会话"
        meta["session_id"] = sid
        meta["updated_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            _write_json(_session_meta_path(sf), meta)
        except OSError:
            return False
    return True


def delete_session(project_folder: str, sid: str) -> bool:
    """删除会话文件夹（含其中的上下文、痕迹与产物）。"""
    import shutil
    if not valid_session_id(sid):
        return False
    root = _project_path(project_folder)
    sf = _session_folder(root, sid)
    # 双保险：目标必须真的落在 sessions/ 容器内
    sessions_root = os.path.abspath(ws_sessions_dir(root))
    if os.path.commonpath([os.path.abspath(sf), sessions_root]) != sessions_root:
        return False
    if not _is_session_dir(sf):
        return False
    # Windows 下文件被占用时 rmtree 会静默半途而废：先重试一次，
    # 再校验目录是否真的消失，没删干净就如实返回 False（不谎报成功）。
    shutil.rmtree(sf, ignore_errors=True)
    if os.path.isdir(sf):
        shutil.rmtree(sf, ignore_errors=True)
    if os.path.isdir(sf):
        return False
    return True


_ARCHIVE_SUMMARY_MAX = 220
_ARCHIVE_DRAFT_MARKERS = ("<tool_call>", "<function_calls>", "<think>", "</think>")


def _summary_clip(text: str, limit: int) -> str:
    """压成单行并按字符截断（摘要只用于列表展示与关键词检索）。"""
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return ""
    return s[:limit] + ("…" if len(s) > limit else "")


def build_archive_summary(obj: dict | None,
                          max_chars: int = _ARCHIVE_SUMMARY_MAX) -> str:
    """从会话上下文**抽取式**生成简短归档摘要：纯本地，不额外调用大模型。

    长会话的 context.json 可能几十万字符，仅为写 200 字摘要再跑一遍模型很不
    划算（用户 2026-11-21 明确提过这个顾虑）。这里只做一次线性扫描，取三类
    信息密度最高的片段，并保留原文关键词——摘要同时也是 `search_history` 的
    检索字段，改写成抽象概括反而会丢失可搜性：

      * 首条用户消息：会话主题；
      * 最近一条用户消息：聊到哪儿了；
      * 最后一条「有效」助手回复：跳过占位、工具轮消息、超长思考草稿残片。

    返回空字符串表示没有可总结的内容（调用方此时不要覆盖已有摘要）。
    """
    msgs = (obj or {}).get("messages") or []
    if not isinstance(msgs, list):
        return ""
    users: list[str] = []
    last_answer = ""
    for m in msgs:
        if not isinstance(m, dict):
            continue
        text = content_text(m.get("content")).strip()
        if not text:
            continue
        role = m.get("role")
        if role == "user":
            users.append(text)
        elif role == "assistant" and not m.get("tool_calls"):
            if (text == UNFINISHED_ANSWER_PLACEHOLDER or len(text) > 4000
                    or any(k in text for k in _ARCHIVE_DRAFT_MARKERS)):
                continue
            last_answer = text
    seg: list[str] = []
    if users:
        seg.append("主题：" + _summary_clip(users[0], 70))
        if len(users) > 1 and users[-1] != users[0]:
            seg.append("近况：" + _summary_clip(users[-1], 45))
    if last_answer:
        seg.append("末答：" + _summary_clip(last_answer, 70))
    if not seg:
        return ""
    seg.append(f"{len(msgs)} 条消息")
    return _summary_clip("；".join(seg), max_chars)


def archive_session(project_folder: str, sid: str, summary: str | None = None) -> bool:
    """归档会话：在 .workspace.json 标记 archived / archived_at / summary，不移动文件。

    归档后前端从常规列表隐藏（移入「已归档」分组）；文件原样保留，
    可被 search_history 工具检索。summary 为 None 时不改动已有摘要。
    """
    if not valid_session_id(sid):
        return False
    root = _project_path(project_folder)
    sf = _session_folder(root, sid)
    if not _is_session_dir(sf):
        return False
    with _folder_lock(sf):
        meta = _read_session_meta(sf) or {
            "session_id": sid, "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        meta["archived"] = True
        meta["archived_at"] = datetime.now().isoformat(timespec="seconds")
        if summary is not None:
            meta["summary"] = summary
        meta["updated_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            _write_json(_session_meta_path(sf), meta)
        except OSError:
            return False
    return True


def unarchive_session(project_folder: str, sid: str) -> bool:
    """取消归档：清除 archived / archived_at 标记（保留原 summary 供检索）。"""
    if not valid_session_id(sid):
        return False
    root = _project_path(project_folder)
    sf = _session_folder(root, sid)
    if not _is_session_dir(sf):
        return False
    meta = _read_session_meta(sf)
    if meta is None:
        return False
    if "archived" not in meta and "archived_at" not in meta:
        return True    # 本就未归档，视为成功
    with _folder_lock(sf):
        # 锁内重读：避免用锁外读到的旧 meta 覆盖并发修改。
        meta = _read_session_meta(sf) or meta
        meta.pop("archived", None)
        meta.pop("archived_at", None)
        meta["updated_at"] = datetime.now().isoformat(timespec="seconds")
        try:
            _write_json(_session_meta_path(sf), meta)
        except OSError:
            return False
    return True


# ---------- 会话引用：跨会话定位 ----------
# 引用串格式固定为 `@会话:<工作空间名>/<会话id>`（会话 id 就是 sessions/ 下的
# 目录名，全局唯一）。前端右键菜单负责生成 / 解析，模型侧靠系统提示里的
# 【会话引用】段知道怎么读；两边共用本文件的 find_session_by_ref 做定位。
REF_PREFIX = "@会话:"


def _norm_ref_token(s: str) -> str:
    """引用串归一化：去空白、去包裹的尖括号 / 引号，便于模型手写时容错。"""
    t = str(s or "").strip()
    t = re.sub(r"\s+", "", t)
    return t.strip("<>「」【】\"'`")


def session_ref(ws_name: str | None, sid: str) -> str:
    """生成引用串：`@会话:<工作空间名>/<会话id>`。"""
    return f"{REF_PREFIX}{(ws_name or '').strip()}/{sid}"


def _ref_result(s: dict, pmeta: dict) -> dict:
    """会话对象 + 引用定位所需的元信息（工作空间名 / 路径 / 文件夹）。"""
    out = dict(s)
    out["workspace"] = pmeta.get("name") or ""
    out["workspace_path"] = pmeta.get("path") or ""
    out["folder"] = s.get("folder") or ""
    return out


def find_session_by_ref(ref: str) -> dict | None:
    """按引用串在所有已登记工作空间里定位会话，返回会话条目（含 folder）。

    · 完整形式 `@会话:工作空间名/会话id` -> 只查那个工作空间；
    · 只给 `@会话:会话id`               -> 按 id 在所有工作空间里找
      （id 是时间戳目录名，重名概率极低；真撞上就返回第一个并附 matches）。

    找不到返回 None；命中多个时结果里带 matches（其余候选的简要信息）。
    """
    t = _norm_ref_token(ref)
    if not t:
        return None
    if t.startswith(REF_PREFIX):
        t = t[len(REF_PREFIX):]
    t = t.strip("/")
    if not t:
        return None
    if "/" in t:
        ws_name, _, sid = t.rpartition("/")
        ws_name, sid = ws_name.strip(), sid.strip()
        if not sid:
            return None
        for pmeta in list_projects():
            if (pmeta.get("name") or "") != ws_name:
                continue
            s = get_session(pmeta["path"], sid)
            if s is not None:
                return _ref_result(s, pmeta)
        return None
    sid = t
    hits = []
    for pmeta in list_projects():
        s = get_session(pmeta["path"], sid)
        if s is not None:
            hits.append(_ref_result(s, pmeta))
    if not hits:
        return None
    if len(hits) > 1:
        hits[0]["matches"] = [
            {"workspace": h["workspace"], "name": h["name"]} for h in hits[1:]
        ]
    return hits[0]


def resolve_session(project_folder: str | None, sid: str | None = None) -> tuple[dict, str, dict]:
    """解析（工作空间, 会话）：缺失则新建。返回 (ws_meta, session_folder, session_meta)。

    复用于 /api/chat、/api/tasks 等对话入口；session_folder 可直接传给
    save_context / load_context / archive_context / load_agent_history / save_agent_history。

    未指定工作空间 -> 默认 ~/.dsone；指定了文件夹 -> 就地初始化 <root>/.dsone/。
    会话缺失 -> 新建一个以当前时间命名的会话文件夹。
    """
    if project_folder:
        root = _project_path(project_folder)
        _registry_upsert(root)      # 外部地址登记（默认工作空间也确保有名字条目）
    else:
        root = PROJECTS_ROOT
    os.makedirs(ws_sessions_dir(root), exist_ok=True)
    sobj = get_session(root, sid) if sid else None
    if sobj is None:
        smeta = create_session(root)
    else:
        smeta = {
            "id": sobj["id"], "name": sobj.get("name"),
            "project": root, "folder": sobj["folder"],
            "created_at": sobj.get("created_at"),
            "updated_at": sobj.get("updated_at"),
            "message_count": len(sobj.get("messages") or []),
        }
    return _decorate(root), smeta["folder"], smeta
