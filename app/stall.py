"""
Agent 停滞检测与「进展驱动」预算（2026-11-19）。

背景：原先 ``tools.bash.max_rounds`` 一个计数器同时承担两件事——
  ① 防止模型无限调工具（保险丝）；② 期望它「卡住时换方式」。
实际只有 ①生效：从第一次模型调用起无差别倒计时，最后一轮还禁用工具，
正常的多步改动也会被腰斩；模型反复跑同一条失败命令反而能安稳烧完预算。

本模块把 ②拆成独立信号，只回答一个问题：**这一轮有没有新进展？**

设计约束（项目铁律）：
  * 纯服务端状态，不落盘、不进 L0 固定 system / L3 / tools schema /
    compute_identity —— 不改 KV 前缀缓存的任一组成项。
  * 给模型的引导只写进**当轮 tool 结果的字段**（本来就是新增 token），
    给人看的提醒走独立 SSE 事件，绝不塞进 messages 里当系统指令。
  * 不判断「模型是不是在认真换方案」这种语义问题，只看可观测事实：
    成功结果是否带来新签名、是否产生文件改动、用户是否插入引导。

配置（``tools.bash`` 扁平字段，缺省即用 DEFAULTS）：
    stall_enabled              总开关
    stall_threshold            连续几轮无进展开始提示换策略（默认 3）
    stall_extension_rounds     预算将尽且有进展时每次追加几轮（默认 8，0 = 关闭）
    stall_max_extensions       最多续期几次（默认 2）
    stall_hard_block_repeat    连续无进展更深时拦截与上一轮相同的命令
    stall_no_change_threshold  连续 N 轮零文件改动（只读探索）→ 引导动手或给结论
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "threshold": 3,
    "extension_rounds": 8,
    "max_extensions": 2,
    "hard_block_repeat": True,
    "no_change_threshold": 4,
}

# 显式设定得很小的预算（单测 / 受限场景）不自动扩，保证 max_rounds=3 的
# 既有回归行为逐事件不变；生产默认 8 / 用户配置 20 以上才谈续期。
MIN_AUTO_EXTEND_ROUNDS = 10

_RANGES = {
    "threshold": (1, 20),
    "extension_rounds": (0, 32),
    "max_extensions": (0, 8),
    "no_change_threshold": (1, 20),
}

_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T _]\d{2}[:-]\d{2}[:-]\d{2}")
_TMP_RE = re.compile(r"[\\/]\.dsone[\\/]tmp[\\/][\w.-]+")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_LONG_NUM_RE = re.compile(r"\b\d{6,}\b")
_WS_RE = re.compile(r"\s+")
# 只有执行类工具的命令才参与「重复命令」判定与硬拦截：run_tasks 等工具的
# command 常为空，空串归一化后互相相同，会把正常拆分误伤成重复调用。
_EXEC_TOOLS = ("run_bash", "run_code")


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("false", "0", "no", "off", "")


def resolve_config(bash_cfg: dict | None) -> dict[str, Any]:
    """从 tools.bash 配置里解析停滞检测参数（缺省 / 脏值一律收敛到默认）。"""
    src = bash_cfg if isinstance(bash_cfg, dict) else {}
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        field = "stall_" + key
        if field in src and src[field] is not None:
            out[key] = src[field]
    for key, (lo, hi) in _RANGES.items():
        try:
            out[key] = max(lo, min(hi, int(out[key])))
        except (TypeError, ValueError):
            out[key] = DEFAULTS[key]
    for key in ("enabled", "hard_block_repeat"):
        out[key] = _as_bool(out[key], bool(DEFAULTS[key]))
    return out


def normalize_command(command: Any) -> str:
    """命令归一化：抹掉时间戳、临时目录、随机 id 等每轮都变但与意图无关的片段。"""
    text = str(command or "")
    text = _TS_RE.sub("#TS#", text)
    text = _TMP_RE.sub("/.dsone/tmp/#ID#", text)
    text = _HEX_RE.sub("#ID#", text)
    text = _LONG_NUM_RE.sub("#N#", text)
    return _WS_RE.sub(" ", text).strip().lower()


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


def command_key(command: Any) -> str:
    return _digest(normalize_command(command))


def result_key(result: Any) -> str:
    """工具结果指纹：只取稳定字段。

    ``rounds_left`` / ``stall_streak`` / ``stall_hint`` 是每轮动态注入的，
    绝不能进签名，否则「光是字段变了」就会被误判成有进展。调用方也必须先
    observe 再注入，保证这里拿到的结果是原始执行结果。
    """
    r = result if isinstance(result, dict) else {}
    parts = (
        "1" if r.get("ok") else "0",
        str(r.get("exit_code") or ""),
        str(r.get("stdout") or "")[:400],
        str(r.get("stderr") or "")[:400],
        str(r.get("error") or "")[:200],
        str(r.get("hint") or "")[:200],
    )
    return _digest("\x1f".join(parts))


def blocked_result(command: str, streak: int, hint: str) -> dict:
    """硬拦截重复命令时回喂模型的结果（不执行命令，也不产生副作用）。"""
    short = str(command or "")[:160]
    return {
        "ok": False,
        "error": f"重复命令已被拦截：已连续 {streak} 轮没有新进展（{short}）",
        "hint": hint,
        "stall_blocked": True,
        "exit_code": None,
        "stdout": "",
        "stderr": "",
    }


class StallTracker:
    """一次请求（或一条子任务）内的停滞状态机。"""

    def __init__(self, cfg: dict | None = None):
        self.cfg = resolve_config(cfg)
        self.streak = 0
        self.rounds = 0
        self.no_change_rounds = 0
        self.last_keys: set[str] = set()
        self.last_success_sig = ""

    @property
    def enabled(self) -> bool:
        return bool(self.cfg["enabled"])

    @property
    def block_after(self) -> int:
        return int(self.cfg["threshold"]) + 2

    def hint(self) -> str:
        return (
            f"【停滞提示】已连续 {self.streak} 轮没有取得新进展。"
            "禁止原样重试上一条命令；请换一类方案：改用 POSIX 写法、缩小路径或搜索范围、"
            "用 run_code 代替 shell、先读 stderr/error 定位根因，或信息不足时直接向用户说明并提问。"
            "若目标其实已达成，直接给出结论，不要再调用工具。"
        )

    def no_change_hint(self) -> str:
        return (
            f"【只读探索提醒】已连续 {self.no_change_rounds} 轮没有任何文件改动。"
            "若只是在读取、搜索或查看，请尽快开始动手修改，或直接给出结论；"
            "继续只读探索不会带来新进展。"
        )

    def observe(self, *, dispatch: list, results_by_id: dict,
                changes: list | None = None, steered: bool = False) -> dict:
        """评估一轮工具执行的进展，返回本轮的引导信息。

        ``dispatch`` 是 agent_loop 的 [(tc, arguments, command, call_id), ...]；
        ``results_by_id`` 必须是**尚未注入动态字段**的原始执行结果。
        """
        self.rounds += 1
        keys: set[str] = set()
        ok_any = False
        sig_parts: list[tuple[str, str, bool]] = []
        for item in dispatch:
            tc = item[0] if item and isinstance(item[0], dict) else {}
            command = item[2] if len(item) > 2 else ""
            call_id = item[3] if len(item) > 3 else ""
            key = command_key(command)
            if tc.get("name") in _EXEC_TOOLS:
                keys.add(key)
            r = results_by_id.get(call_id) or {}
            ok = bool(r.get("ok")) if isinstance(r, dict) else False
            ok_any = ok_any or ok
            sig_parts.append((key, result_key(r), ok))
        sig = _digest(repr(sorted(sig_parts, key=str)))
        progress = (bool(changes) or bool(steered)
                    or (ok_any and sig != self.last_success_sig))
        self.streak = 0 if progress else self.streak + 1
        # 「连续无文件改动」独立计数器：只读探索（grep/cat/sed 等）不产生
        # changes，但 sig 变化会让 progress=True、streak 清零——旧口径下
        # 纯读调研能无限续期却永远不动手。这里单独计数，不改 streak 口径。
        if changes:
            self.no_change_rounds = 0
        else:
            self.no_change_rounds += 1
        if ok_any:
            self.last_success_sig = sig
        repeated = [item[2] for item in dispatch
                    if len(item) > 2
                    and isinstance(item[0], dict)
                    and item[0].get("name") in _EXEC_TOOLS
                    and command_key(item[2]) in self.last_keys]
        self.last_keys = keys
        warning = self.enabled and self.streak >= int(self.cfg["threshold"])
        no_change = (self.enabled
                     and self.no_change_rounds >= int(self.cfg["no_change_threshold"]))
        return {
            "progress": progress,
            "streak": self.streak,
            "warning": warning,
            "no_change": no_change,
            "no_change_rounds": self.no_change_rounds,
            "repeated": [str(c or "")[:120] for c in repeated[:3]],
            "hint": self.hint() if warning else "",
            "no_change_hint": self.no_change_hint() if no_change else "",
        }

    def blocked_calls(self, dispatch: list) -> set[str]:
        """连续无进展更深时，拦下与上一轮完全相同命令的调用（换写法不受影响）。"""
        if not self.enabled or not self.cfg["hard_block_repeat"]:
            return set()
        if self.streak < self.block_after:
            return set()
        out = set()
        for item in dispatch:
            if len(item) <= 3:
                continue
            tc = item[0] if isinstance(item[0], dict) else {}
            if tc.get("name") not in _EXEC_TOOLS:
                continue
            if command_key(item[2]) in self.last_keys:
                out.add(item[3])
        return out

    def can_extend(self, base_budget: int, extensions_used: int) -> bool:
        return bool(
            self.enabled
            and int(self.cfg["extension_rounds"]) > 0
            and extensions_used < int(self.cfg["max_extensions"])
            and base_budget >= MIN_AUTO_EXTEND_ROUNDS
        )
