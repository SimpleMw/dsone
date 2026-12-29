"""工具结果跨轮历史改造的自测（不依赖模型服务）。

运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_tool_history.py
覆盖：紧凑化 / 稳定 id / 衰减幂等 / 配对修复 / 裁剪保护 / merge 顺序修正 /
      普通模式降级 / 两轮落盘后发给模型的形态稳定性。
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import tool_history as th
from app import context_manager as cm
from app import workspace as ws
from app import llm
from app import agent_loop as al
from app import tools as tools_mod

PASS = 0
FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL:", name, extra)


def trace_round(rid, n_calls=1, out_len=6000, args_len=0):
    """构造一轮原始轨迹（agent_loop 导出的形态）。"""
    big = "X" * out_len
    calls = []
    tools = []
    for i in range(n_calls):
        cid = f"{rid}_call{i}"
        args = json.dumps({"command": "Q" * args_len}) if args_len else json.dumps({"command": "echo hi"})
        calls.append({"id": cid, "type": "function",
                      "function": {"name": "run_bash", "arguments": args}})
        tools.append({"role": "tool", "tool_call_id": cid,
                      "content": json.dumps({"env": "bash", "ok": True,
                                             "exit_code": 0, "stdout": big,
                                             "stderr": "", "truncated": False},
                                            ensure_ascii=False)})
    return [{"role": "assistant", "content": "先跑一下", "tool_calls": calls}] + tools


def main():
    cfg = th.effective_config({"tool_history": {"max_result_chars": 2000,
                                                "max_arguments_chars": 1000,
                                                "keep_recent_rounds": 2}})

    # ---------------- 1. 紧凑化 ----------------
    print("[1] clip / compact_result / compact_arguments")
    clipped = th.clip_text("A" * 10000, 2000)
    ok(len(clipped) < 2300, "截断后长度受控", len(clipped))
    ok(clipped.startswith("A") and clipped.rstrip().endswith("A"), "首尾都保留")
    ok("中间省略" in clipped, "带省略标记")

    raw = json.dumps({"env": "bash", "ok": False, "exit_code": 49,
                      "stdout": "S" * 9000, "stderr": "E" * 3000,
                      "truncated": False}, ensure_ascii=False)
    cr = th.compact_result(raw, 2000)
    obj = json.loads(cr)              # 必须仍是合法 JSON
    ok(len(cr) < 2600, "tool 结果 JSON 截断后长度受控", len(cr))
    ok(obj["exit_code"] == 49 and obj["ok"] is False, "元数据字段完整保留")
    ok(len(obj["stdout"]) < 9000 and "中间省略" in obj["stdout"], "stdout 已截断")
    ok(th.compact_result("短文本", 2000) == "短文本", "短文本不动")
    ok(th.compact_result("不是json" * 2000, 2000).count("中间省略") == 1,
       "非 JSON 走纯文本截断")

    arg = json.dumps({"command": "Z" * 5000})
    arg2, replaced = th.compact_arguments(arg, 1000)
    ok(replaced and isinstance(json.loads(arg2), dict), "超长 arguments 换成合法 JSON 对象")
    ok(th.compact_arguments('{"command":"ls"}', 1000)[1] is False, "短 arguments 不动")

    # ---------------- 2. 本轮轨迹 → 落盘消息 ----------------
    print("[2] compact_trace")
    tr = trace_round("r1", n_calls=2, out_len=9000, args_len=4000)
    msgs = th.compact_trace(tr, assistant_id="a1", cfg=cfg)
    ok(len(msgs) == 3, "1 个 assistant + 2 条 tool", len(msgs))
    ok(msgs[0]["role"] == "assistant" and len(msgs[0]["tool_calls"]) == 2,
       "assistant 保留两个 tool_calls")
    ok([m["role"] for m in msgs[1:]] == ["tool", "tool"], "tool 消息顺序")
    ok([m["tool_call_id"] for m in msgs[1:]] ==
       [c["id"] for c in msgs[0]["tool_calls"]], "tool_call_id 严格配对")
    ok(all(m["id"].startswith("a1:") for m in msgs), "id 带 assistant_id 前缀")
    ok(th.compact_trace(tr, assistant_id="a1", cfg=cfg) and
       [m["id"] for m in msgs] ==
       [m["id"] for m in th.compact_trace(tr, assistant_id="a1", cfg=cfg)],
       "重复调用 id 稳定（merge 去重的前提）")
    ok(all(len(m["content"]) < 3000 for m in msgs[1:]), "落盘 tool 正文已紧凑化")
    ok(all("include_in_context" in m for m in msgs), "都带 include_in_context")
    ok(all(json.loads(m["content"])["exit_code"] == 0 for m in msgs[1:]),
       "紧凑化后仍是合法 JSON")
    ok(th.compact_trace(tr, assistant_id="a1",
                        cfg=th.effective_config({"tool_history": {"enabled": False}})) == [],
       "总开关关闭时不落轨迹")
    ok(th.compact_trace([], assistant_id="a1", cfg=cfg) == [], "空轨迹返回空")

    # ---------------- 3. 分组 / 衰减 ----------------
    print("[3] tool_rounds / decay_old_tool_results")
    history = []
    for i, rid in enumerate(("r1", "r2", "r3", "r4")):
        history += [{"id": f"u{i}", "role": "user", "content": "跑一下"}]
        history += th.compact_trace(trace_round(rid), assistant_id=f"a{i}", cfg=cfg)
        history += [{"id": f"a{i}", "role": "assistant", "content": f"第{i}轮结论"}]
    rounds = th.tool_rounds(history)
    ok(len(rounds) == 4, "识别出 4 个 API round", len(rounds))
    ok(all(r["end"] - r["start"] == 2 for r in rounds), "每组 = assistant + 1 tool")

    before_roles = [m["role"] for m in history]
    decayed, changed = th.decay_old_tool_results(history, cfg=cfg)
    # 2026-11-15：衰减只占位化 role=tool 结果，不再动 assistant 的参数
    # （旧版把参数换成 {"_note":...}，会被模型当参数模板照抄）。
    ok(changed == 2, "前 2 轮只占位化 2 条结果，参数不变", changed)
    ok([m["role"] for m in decayed] == before_roles, "角色序列完全不变")
    ok(len(decayed) == len(history), "消息数量完全不变")
    ids_before = [[history[i].get("tool_call_id") for i in r["tool_idx"]]
                  for r in th.tool_rounds(history)]
    ok(all(len(g) == 1 and g[0] for g in ids_before), "配对仍在（分组未拆）")
    r0, r1, r2, r3 = th.tool_rounds(decayed)
    ok(decayed[r0["tool_idx"][0]]["content"].startswith(th.RESULT_PLACEHOLDER_PREFIX),
       "第 1 轮结果占位化")
    ok(not decayed[r3["tool_idx"][0]]["content"].startswith(th.RESULT_PLACEHOLDER_PREFIX),
       "最近 2 轮结果保留完整")
    ok(json.loads(decayed[r0["start"]]["tool_calls"][0]["function"]["arguments"]),
       "旧轮 arguments 仍是合法 JSON")
    ok("_note" not in decayed[r0["start"]]["tool_calls"][0]["function"]["arguments"],
       "旧轮 arguments 保留真实字段，不再换成 _note 占位")
    again, changed2 = th.decay_old_tool_results(decayed, cfg=cfg)
    ok(changed2 == 0, "衰减幂等：第二次不再改动（不会每轮重写前缀）")
    ok(again[r0["tool_idx"][0]]["content"] == decayed[r0["tool_idx"][0]]["content"],
       "占位符逐字稳定")
    ok(th.decay_old_tool_results(history, cfg=th.effective_config(
        {"tool_history": {"keep_recent_rounds": 0}}))[1] == 0,
       "keep=0 时不衰减")

    # ---------------- 4. 配对修复 ----------------
    print("[4] repair_tool_pairs")
    seq = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "run_bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "done"},
    ]
    ok(cm.repair_tool_pairs(seq) is seq, "正常序列纯 no-op（不复制不改写）")
    broken = [seq[0], seq[1], seq[3]]
    fixed = cm.repair_tool_pairs(broken)
    ok(len(fixed) == 4 and fixed[2]["role"] == "tool"
       and fixed[2]["tool_call_id"] == "c1", "缺结果时补齐固定占位 tool 消息")
    orphan = [seq[0], seq[2], seq[3]]
    fixed2 = cm.repair_tool_pairs(orphan)
    ok(fixed2[1]["role"] == "user" and "历史工具输出" in fixed2[1]["content"],
       "孤儿 tool 降级为 user 文本，不冒充工具结果")
    ok(not any(m.get("role") == "tool" for m in fixed2), "降级后无孤立 tool 消息")

    # ---------------- 5. token 计算 / 策略出口 ----------------
    print("[5] count_tokens / apply_context_strategy / truncate")
    plain = [{"role": "assistant", "content": ""}]
    with_calls = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "x", "function": {"name": "run_bash", "arguments": "Q" * 4000}}]}]
    ok(cm.count_tokens(with_calls) > cm.count_tokens(plain) + 500,
       "arguments 计入 token 预算",
       (cm.count_tokens(with_calls), cm.count_tokens(plain)))

    managed, info = cm.apply_context_strategy(
        [{"role": "system", "content": "S"}] + seq)
    ok(info.get("tool_pairs_repaired") is None, "正常工具轨迹不需要修复")
    ok(len(managed) == 5, "passthrough 原样下发工具轨迹", len(managed))

    long_hist = ([{"role": "system", "content": "S"}]
                 + [{"role": "user", "content": "q"}]
                 + history
                 + [{"role": "user", "content": "最后问题"}])
    trunc_cfg = {"strategy": "truncate",
                 "truncate": {"max_history_turns": 6, "max_history_tokens": 300,
                              "reserve_response_tokens": 10, "keep_head_turns": 1}}
    t_managed, t_info = cm.apply_context_strategy(long_hist, config=trunc_cfg)
    ok(t_info["strategy"] == "truncate", "truncate 策略生效")
    ok(len(t_managed) < len(long_hist), "确实裁掉了中间段")
    # 裁剪后每条 tool 消息都必须有前置 assistant(tool_calls) 配对
    expect = set()
    orphan_found = False
    for m in t_managed:
        if not isinstance(m, dict):
            continue
        if m.get("tool_calls"):
            expect = {c.get("id") for c in m["tool_calls"]}
        elif m.get("role") == "tool":
            if m.get("tool_call_id") not in expect:
                orphan_found = True
    ok(not orphan_found, "裁剪后没有孤儿 tool 消息")
    ok(t_info.get("managed_tokens", 0) <= 300 + 50 or t_info.get("dropped_turns", 0) > 0,
       "token 预算确实起作用")

    # ---------------- 6. merge 顺序修正 / 不落盘内部字段 ----------------
    print("[6] workspace merge 顺序修正")
    existing = [{"id": "u0", "role": "user", "content": "跑一下"},
                {"id": "final", "role": "assistant", "content": "结论"}]
    incoming = [
        {"id": "u0", "role": "user", "content": "跑一下"},
        {"id": "trace:tc", "role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "run_bash", "arguments": "{}"}}]},
        {"id": "trace:tool", "role": "tool", "tool_call_id": "c1",
         "content": '{"ok":true}'},
        {"id": "final", "role": "assistant", "content": "结论",
         "_insert_after": "trace:tool"},
    ]
    merged = ws._merge_messages(existing, incoming)
    ok([m["id"] for m in merged] == ["u0", "trace:tc", "trace:tool", "final"],
       "前端先写 assistant 时，轨迹仍排在最终答案之前",
       [m["id"] for m in merged])
    with tempfile.TemporaryDirectory() as td:
        ws.save_context(td, incoming)
        disk = ws.load_context(td)["messages"]
        ok(all("_insert_after" not in m for m in disk), "内部提示字段不落盘")
        ok([m["id"] for m in disk] == [m["id"] for m in merged], "落盘顺序一致")

    # ---------------- 7. 普通模式降级 ----------------
    print("[7] sanitize_messages 降级")
    san = llm.sanitize_messages(seq)
    ok(not any(m["role"] == "tool" for m in san), "普通模式不发送孤立 tool 消息")
    ok(any("历史工具输出" in m["content"] for m in san), "工具输出降级为文本附注")
    ok(any("历史工具调用" in m["content"] for m in san), "调用摘要保留在 assistant 文本里")
    ok(any("run_bash" in m["content"] for m in san), "保留工具名")

    # ---------------- 8. 两轮落盘 → 发给模型的形态稳定 ----------------
    print("[8] 两轮端到端形态稳定性")
    with tempfile.TemporaryDirectory() as td:
        disk_msgs = [{"id": "sys", "role": "system", "content": "S"},
                     {"id": "u1", "role": "user", "content": "跑第 1 个命令"}]
        sent_forms = []
        for turn in (1, 2, 3):
            # 入口：衰减旧结果（模拟服务端 _handle_chat）
            incoming_msgs, _ = th.decay_old_tool_results(
                [dict(m) for m in disk_msgs], cfg=cfg)
            sent_forms.append([(m["role"], m.get("content", "")[:40])
                               for m in incoming_msgs])
            # 本轮轨迹 + 最终答案
            new_trace = th.compact_trace(trace_round(f"t{turn}", out_len=9000),
                                         assistant_id=f"a{turn}", cfg=cfg)
            full = incoming_msgs + new_trace + [
                {"id": f"a{turn}", "role": "assistant",
                 "content": f"第{turn}轮结论", "include_in_context": True,
                 "_insert_after": new_trace[-1]["id"]}]
            disk_cfg = dict(cfg)
            disk_cfg["keep_recent_rounds"] = cfg["keep_recent_rounds"] + 1
            full, _ = th.decay_old_tool_results(full, cfg=disk_cfg)
            ws.save_context(td, full)
            disk_msgs = ws.load_context(td)["messages"]
            ok(all("_insert_after" not in m for m in disk_msgs),
               f"第{turn}轮落盘无内部字段")

        ok(len(th.tool_rounds(disk_msgs)) == 3, "3 轮轨迹全部落盘")
        ok(len(disk_msgs[-1]["content"]) > 0, "最终答案在最后")
        # 第 3 轮入口所见：最早一轮应已占位，且形态应与磁盘一致
        final_incoming, _ = th.decay_old_tool_results(
            [dict(m) for m in disk_msgs], cfg=cfg)
        r = th.tool_rounds(final_incoming)
        ok(final_incoming[r[0]["tool_idx"][0]]["content"].startswith(
            th.RESULT_PLACEHOLDER_PREFIX), "最旧一轮在入口被占位化")
        ok(not final_incoming[r[-1]["tool_idx"][0]]["content"].startswith(
            th.RESULT_PLACEHOLDER_PREFIX), "最近一轮仍保留完整 stdout")
        # 入口衰减幂等：同一份磁盘历史算两次结果逐字一致
        again_in, _ = th.decay_old_tool_results(
            [dict(m) for m in final_incoming], cfg=cfg)
        ok([m.get("content") for m in again_in] ==
           [m.get("content") for m in final_incoming],
           "入口衰减逐字幂等（发给模型的前缀稳定）")

    # ---------------- 9. 模型照抄历史占位符的防护 ----------------
    # 背景：旧版衰减落盘的 {"_note":...} 参数占位没有任何真实字段，模型会
    # 把它当参数模板原样输出（会话 22-24-47 / 22-51-37 实测）。现在新会话
    # 不再生成、旧会话磁盘会被幂等还原，但执行侧仍保留这道兜底，防止模型
    # 从其它渠道抄到同类占位对象。
    print("[9] 占位参数拦截 / 完整参数落盘 / 空 query 纠正")
    real_case = ('{"_note":"历史工具调用参数已略去；完整参数见同轮 role=tool 的 '
                 '_history.file（agent-history.json）中该 call_id 的 '
                 'arguments / arguments_raw"}')
    ok(th.is_arguments_placeholder(th.ARGUMENTS_PLACEHOLDER), "新占位符字符串可识别")
    ok(th.is_arguments_placeholder(th.LEGACY_ARGUMENTS_PLACEHOLDER), "旧占位符字符串可识别")
    ok(th.is_arguments_placeholder(real_case), "模型紧凑照抄变体可识别")
    ok(th.is_arguments_placeholder(json.loads(real_case)), "已解析 dict 可识别")
    ok(th.is_arguments_placeholder({"_note": "历史工具调用参数已略去"}), "改写文案可识别")
    ok(not th.is_arguments_placeholder('{"query": "电影 推荐"}'), "真实 websearch 参数不误伤")
    ok(not th.is_arguments_placeholder({"command": "pwd"}), "真实 run_bash 参数不误伤")
    ok(not th.is_arguments_placeholder("{oops"), "非法 JSON 不算占位符")
    ok(not th.is_arguments_placeholder({"_note": "随手写的备注"}), "普通 _note 字段不误杀")

    parsed = al._parse_arguments(real_case)
    ok(isinstance(parsed, dict) and "query" not in parsed,
       "占位参数能解析但无真实字段（复现根因）")
    bad = al._placeholder_arguments_result("websearch", parsed)
    ok(isinstance(bad, dict) and bad.get("ok") is False, "照抄占位符 → 明确失败结果")
    ok(bool(bad) and "禁止照抄" in bad.get("error", ""), "错误点破根因")
    ok(bool(bad) and '{"query"' in bad.get("error", ""), "错误给出真实参数示例")
    ok(al._placeholder_arguments_result("websearch", {"query": "电影"}) is None,
       "正常参数不拦截")
    ok(al._placeholder_arguments_result("run_bash", parsed) is not None,
       "拦截对所有工具通用，不只 websearch")

    empty = tools_mod.run_websearch("")
    ok(empty.get("ok") is False and empty.get("duration_ms") == 0,
       "空 query 不联网、0ms 返回")
    ok('"query"' in empty.get("error", "") and "禁止" in empty.get("error", ""),
       "空 query 文案带示例与禁止照抄提示")

    ev = {"type": "tool_call", "name": "websearch", "call_id": "c1",
          "arguments": {"query": "电影"}, "arguments_raw": '{"query":"电影"}',
          "command": "", "at": "2026-11-15T17:21:51"}
    entry = th.tool_entry_from_event(ev)
    ok(entry.get("arguments") == {"query": "电影"}, "落盘含完整 arguments")
    ok(entry.get("arguments_raw") == '{"query":"电影"}', "落盘含一字不改的 arguments_raw")
    entry2 = th.tool_entry_from_event(
        {"name": "websearch", "arguments": {"query": "电影"}})
    ok("arguments" in entry2 and "arguments_raw" in entry2,
       "缺 raw 时自动回落生成，不留空头支票")
    with tempfile.TemporaryDirectory() as td:
        ws.save_agent_history(td, "m1", {"tools": [entry]})
        disk = ws.load_agent_history(td)["by_message"]["m1"]["tools"][0]
        ok(disk.get("arguments") == {"query": "电影"},
           "agent-history.json 落盘后可读回 arguments")
        ok(disk.get("arguments_raw") == '{"query":"电影"}',
           "agent-history.json 落盘后可读回 arguments_raw")

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _src(rel):
        with open(os.path.join(root, rel), encoding="utf-8") as f:
            return f.read()

    # 拆分后子任务接线在 agent_subtasks，拼接检查
    srv, loop = server_code(), "\n".join([_src("app/agent_loop.py"),
                                          _src("app/agent_subtasks.py")])
    ok("tool_entry_from_event(obj)" in srv, "父任务接线到 tool_entry_from_event")
    ok("tool_entry_from_event(o)" in loop, "子任务接线到 tool_entry_from_event")
    ok('"arguments_raw": raw_str' in loop, "SSE tool_call 携带原始参数串")
    ok(loop.count("_placeholder_arguments_result(") >= 3,
       "普通工具与 run_tasks 两条路径都启用拦截")
    # 防回归：纠正逻辑绝不能进 system 提示词 / tools schema（否则前缀缓存失效）
    ok("禁止照抄" not in _src("app/prompt.py"), "纠正文案未注入 L0 system")
    ok("is_arguments_placeholder" not in _src("app/config.py"), "修复未改动配置层")

    print(f"\n{'=' * 46}\nPASS={PASS}  FAIL={FAIL}\n{'=' * 46}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
