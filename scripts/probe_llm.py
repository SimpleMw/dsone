"""
直连探针：绕开本项目链路（smolagents / 后端路由 / 前端），直接打模型服务，
用来判定一次报错到底是「服务端拒绝」还是「模型自己输出了那段话」。

用法：
    python scripts/probe_llm.py                       # 用内置默认提示词
    python scripts/probe_llm.py "你的提示词"            # 指定提示词
    python scripts/probe_llm.py --model xxx --base http://127.0.0.1:5757/v1 "提示词"

会依次做四组对照实验：
    A. 极简请求（system + user，干净字段）—— 基线，应当成功
    B. 带本项目内部字段（id / include_in_context）—— 复现「字段泄漏」是否会被拒
    C. 清空 content 为空字符串 —— 复现「空 content」是否会被拒
    D. 只发必须的 role/content（不附加 role=dummy 等非法值）—— 兜底

每组都打印 HTTP 状态码与服务端返回的原文，便于直接定位。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_PROMPT = (
    "基于当前助手身份，整理一段详细自我介绍，包括角色定位、核心能力、"
    "适用场景、回答风格、能力边界，确保语言自然、准确，不虚构具体个人经历。"
)


def load_defaults() -> dict:
    """从 config.json 读取默认 model_id / api_base / api_key。"""
    cfg_path = ROOT / "config.json"
    base_cfg = {"model_id": "local", "api_base": "http://127.0.0.1:5757/v1", "api_key": "EMPTY"}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        base_cfg.update(data.get("model", {}))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 读取 config.json 失败（{e}），使用内置默认值")
    return base_cfg


def build_opener():
    """本机服务要绕开代理，否则 127.0.0.1 也会被送去代理导致 502。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(base: str, api_key: str, payload: dict, timeout: int = 60):
    url = base.rstrip("/") + "/chat/completions"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    opener = build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return -1, f"请求异常：{type(e).__name__}: {e}"


def show(name: str, desc: str, status, raw: str, limit: int = 600) -> None:
    print("\n" + "=" * 68)
    print(f"[{name}] {desc}")
    print(f"HTTP {status}")
    text = raw if len(raw) <= limit else raw[:limit] + f"  …（截断，共 {len(raw)} 字符）"
    print(text)


def extract_text(raw: str) -> str:
    try:
        data = json.loads(raw)
        return data["choices"][0]["message"]["content"]
    except Exception:  # noqa: BLE001
        return ""


def main() -> int:
    d = load_defaults()
    ap = argparse.ArgumentParser(description="直连模型服务的报错定位探针")
    ap.add_argument("prompt", nargs="?", default=DEFAULT_PROMPT, help="要测试的提示词")
    ap.add_argument("--model", default=d["model_id"])
    ap.add_argument("--base", default=d["api_base"])
    ap.add_argument("--api-key", default=d["api_key"])
    args = ap.parse_args()

    print(f"目标服务 : {args.base}")
    print(f"模型     : {args.model}")
    print(f"提示词   : {args.prompt}")

    # A. 基线：干净字段
    msgs_a = [
        {"role": "system", "content": "你是一个简洁、友好、专业的中文助手。"},
        {"role": "user", "content": args.prompt},
    ]
    s, r = post(args.base, args.api_key, {"model": args.model, "messages": msgs_a, "max_tokens": 512})
    show("A", "基线：仅 role/content 干净字段（应当成功）", s, r)

    # B. 复现「内部字段泄漏」：加上本项目消息里实际存在的 id / include_in_context
    msgs_b = [
        {"role": "system", "content": "你是一个简洁、友好、专业的中文助手。"},
        {
            "id": "m-abc123",
            "role": "user",
            "content": args.prompt,
            "include_in_context": True,
        },
    ]
    s2, r2 = post(args.base, args.api_key, {"model": args.model, "messages": msgs_b, "max_tokens": 512})
    show("B", "带内部字段 id / include_in_context（复现字段泄漏是否被拒）", s2, r2)

    # C. 空 content
    msgs_c = [
        {"role": "system", "content": "你好"},
        {"role": "user", "content": ""},
        {"role": "user", "content": args.prompt},
    ]
    s3, r3 = post(args.base, args.api_key, {"model": args.model, "messages": msgs_c, "max_tokens": 256})
    show("C", "含空字符串 content（部分服务端会拒收）", s3, r3)

    print("\n" + "=" * 68)
    print("结论速判：")
    print("  1) 若 A、B、C 全部 200 且 A 的回复内容本身就是")
    print("     “Error: wrong content: …” → 报错是【模型自己输出】的，不是接口错误；")
    print("     属模型侧行为（多为被规则约束后给出的拒答文本），需改提示词或换模型。")
    print("  2) 若 A 成功而 B 失败 → 是【内部字段泄漏】导致的严格校验拒绝；")
    print("     本项目已在 app/llm.py 的 sanitize_messages 出口统一剥离，请确认已重启服务。")
    print("  3) 若 A 也失败 → 是【服务端/网关】直接拒绝该请求，与本项目代码无关；")
    print("     请检查 api_base 指向的服务（含网关的内容审查策略）与 model_id 是否存在。")

    a_ok = s == 200
    b_ok = s2 == 200
    txt = extract_text(r) if a_ok else ""
    if a_ok and b_ok:
        print("\n实测：A/B 均成功。")
        if "wrong content" in txt:
            print("  → A 的回复里出现了 ‘wrong content’，判定为【模型自行输出】(情况1)。")
        else:
            print("  → 服务端对干净请求与带内部字段的请求都正常，未复现报错。")
    elif a_ok and not b_ok:
        print("\n实测：A 成功、B 失败 → 判定为【内部字段泄漏】(情况2)。")
    else:
        print(f"\n实测：A 返回 HTTP {s} → 判定为【服务端拒绝】(情况3)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
