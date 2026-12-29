"""会话归档 + 跨会话历史检索回归（纯逻辑 / 不启服务 / 不碰真实 ~/.dsone）。

覆盖：
  * build_archive_summary：抽取式摘要（不额外调模型）、跳过半成品占位与
    thinking 草稿、关键词保留、长度上限、空会话兜底；
  * archive_session / unarchive_session：标记、会话文件原样保留、摘要保留；
  * list_sessions：archived / summary 字段；
  * run_search_history：归档会话仍可检索（会话名 / 归档摘要 / 消息正文），
    非归档会话同样可搜（用户 2026-11-21 要求「翻找非归档历史」）；
  * /api/session/archive|unarchive 的 handler 用 FakeHandler 直调（无需 HTTP）；
  * 工具链接线：_TOOL_ORDER 追加 search_history、schema / cfg 注册、
    _TOOL_FIELD_SCHEMA、前端开关与归档 UI、样式、README。

用 managed python 运行：
    python scripts/test_session_archive.py
"""
from server_sources import server_code, server_ast  # noqa: E402
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config as C          # noqa: E402
from app import server as S          # noqa: E402
from app import tools as T           # noqa: E402
from app import workspace as W       # noqa: E402
from app.llm import UNFINISHED_ANSWER_PLACEHOLDER as PH  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    from pathlib import Path as _P
    _root = _P(ROOT) if not isinstance(ROOT, _P) else ROOT
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = _root / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

PASS = 0


def check(cond, msg):
    global PASS
    if not cond:
        raise AssertionError("FAIL: " + msg)
    PASS += 1
    print("ok -", msg)


def src(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------------- 1. 抽取式摘要 ----------------
MSGS = [
    {"id": "m1", "role": "user",
     "content": "我想增加会话归档功能，点击归档后页面不再显示，但历史文件还是保存"},
    {"id": "m2", "role": "assistant", "tool_calls": [{"id": "c1"}],
     "content": "这是工具轮里的计划草稿，不该进摘要"},
    {"id": "m3", "role": "user", "content": "归档时顺便生成一份简短总结"},
    {"id": "m4", "role": "assistant", "content": PH},
    {"id": "m5", "role": "assistant", "content": "草稿" * 6000},
    {"id": "m6", "role": "assistant", "content": "<think>还在想</think>" * 3},
    {"id": "m7", "role": "assistant",
     "content": "已实现：归档标记 + 本地抽取式摘要，不额外调用大模型。"},
]
summary = W.build_archive_summary({"messages": MSGS})
check("会话归档" in summary, "摘要保留首条用户诉求的主题关键词（可检索）")
check("简短总结" in summary, "摘要含最近一条用户提问")
check("不额外调用大模型" in summary, "摘要取到最后的真实结论")
check("工具轮里的计划草稿" not in summary, "跳过 assistant(tool_calls) 消息")
check("未形成结论" not in summary and "草稿" not in summary,
      "跳过半成品占位 / 超长 thinking 草稿 / <think> 残片")
check("\n" not in summary, "摘要压成单行")
check(len(summary) <= W._ARCHIVE_SUMMARY_MAX,
      f"摘要不超过 {W._ARCHIVE_SUMMARY_MAX} 字符（实测 {len(summary)}）")
check(W.build_archive_summary({"messages": []}) == "", "空会话返回空串（不覆盖已有摘要）")
check(W.build_archive_summary(None) == "", "None 上下文不抛异常")
check(len(W.build_archive_summary({"messages": MSGS}, max_chars=40)) <= 41,
      "自定义上限生效（允许末尾省略号多 1 字符）")


# ---------------- 2. 临时工作空间 / 会话 ----------------
_TMP = tempfile.mkdtemp(prefix="dsone_archive_test_")
W.PROJECTS_ROOT = _TMP
W.WS_REGISTRY_PATH = os.path.join(_TMP, "registry.json")
proj = W.create_project()
proj_path = proj["path"]

a = W.create_session(proj_path, name="归档功能讨论")
b = W.create_session(proj_path, name="缓存排查记录")
# 同秒新建会自动加后缀，两个 sid 必须不同
check(a["id"] != b["id"], "同秒新建会话 id 不冲突")

obj_a = {"session_id": a["id"], "created_at": "2026-11-21T10:00:00",
         "messages": MSGS}
obj_b = {"session_id": b["id"], "created_at": "2026-11-21T11:00:00",
         "messages": [
             {"id": "b1", "role": "user", "content": "排查 KV 前缀缓存命中率归零"},
             {"id": "b2", "role": "assistant", "content": "结论：L3 必须冻到 system 末尾。"},
         ]}
W._write_json(os.path.join(a["folder"], "context.json"), obj_a)
W._write_json(os.path.join(b["folder"], "context.json"), obj_b)

ctx_path = os.path.join(a["folder"], "context.json")
hist_path = os.path.join(a["folder"], "agent-history.json")
W._write_json(hist_path, {"by_message": {}})
before_ctx = open(ctx_path, "rb").read()
before_hist = open(hist_path, "rb").read()


class FakeHandler:
    """只实现 handler 用到的三个 I/O 方法，直调 Handler 上的未绑定方法。"""

    def __init__(self, payload):
        self.payload = payload
        self.result = None
        self.error = None

    def _read_json(self):
        return self.payload

    def _json(self, code, obj):
        self.result = (code, obj)

    def _json_error(self, code, msg):
        self.error = (code, msg)


# ---------------- 3. 归档接口（handler 直调） ----------------
h = FakeHandler({"project": proj_path, "id": a["id"]})
S.Handler._handle_session_archive(h)
check(h.error is None and h.result is not None, "归档接口不报解析/参数错")
check(h.result[0] == 200 and h.result[1]["ok"] is True, "归档接口返回 ok=true")
ret_summary = h.result[1]["summary"]
check("会话归档" in ret_summary, "接口自动生成归档摘要（无需前端传、无需调模型）")

meta = W._read_session_meta(a["folder"])
check(meta.get("archived") is True, ".workspace.json 写入 archived=true")
check(bool(meta.get("archived_at")), "写入归档时间")
check(meta.get("summary") == ret_summary, "摘要落到会话元信息")
check(open(ctx_path, "rb").read() == before_ctx, "归档不改动 context.json（历史文件保留）")
check(open(hist_path, "rb").read() == before_hist, "归档不改动 agent-history.json")

listed = {x["id"]: x for x in W.list_sessions(proj_path)}
check(listed[a["id"]]["archived"] is True, "list_sessions 返回归档标记")
check(listed[a["id"]]["summary"] == ret_summary, "list_sessions 返回归档摘要")
check(listed[a["id"]]["message_count"] == len(MSGS), "归档会话消息数未丢")
check(listed[b["id"]]["archived"] is False, "另一会话不受影响")

# 参数校验 / 不存在的会话
h_bad = FakeHandler({"project": proj_path})
S.Handler._handle_session_archive(h_bad)
check(h_bad.error == (400, "project / id 必填"), "缺参数返回 400")
h_404 = FakeHandler({"project": proj_path, "id": "not-exist"})
S.Handler._handle_session_archive(h_404)
check(h_404.error[0] == 404, "不存在的会话返回 404")


# ---------------- 4. 归档后仍可被历史检索找到 ----------------
r = T.run_search_history("会话归档")
check(r["ok"] and r["total"] >= 1, "按主题关键词能搜到会话")
hit_a = [x for x in r["results"] if x["session"] == "归档功能讨论"]
check(bool(hit_a), "归档会话出现在检索结果里")
check(hit_a[0]["archived"] is True, "结果带 archived 标记")
check(hit_a[0]["summary"] == ret_summary, "结果回带归档摘要")
check("name" in hit_a[0]["matched"] or "summary" in hit_a[0]["matched"],
      "命中会话名 / 归档摘要（不必全量扫正文）")

r2 = T.run_search_history("不额外调用大模型")
check(any(x["session"] == "归档功能讨论" for x in r2["results"]),
      "按只出现在消息正文的关键词也能搜到归档会话")
r3 = T.run_search_history("KV 前缀")
check(any(x["session"] == "缓存排查记录" and x["archived"] is False
          for x in r3["results"]), "非归档会话同样可被检索（翻找历史能力未退化）")


# ---------------- 5. 取消归档 ----------------
h2 = FakeHandler({"project": proj_path, "id": a["id"]})
S.Handler._handle_session_unarchive(h2)
check(h2.result == (200, {"ok": True}), "取消归档接口返回 ok=true")
meta2 = W._read_session_meta(a["folder"])
check(not meta2.get("archived"), "archived 标记已清除")
check(meta2.get("summary") == ret_summary, "取消归档保留摘要供后续检索")
check(not W.unarchive_session(proj_path, "not-exist"), "取消不存在的会话返回 False")


# ---------------- 6. 接线静态断言 ----------------
srv = server_code()
check("search_history" in S._TOOL_ORDER, "_TOOL_ORDER 含 search_history")
check(S._TOOL_ORDER[-1] == "load_skill",
      "load_skill 仍是末尾（compute_identity 单独 append 的就是它）")
check(S._TOOL_ORDER == ("bash", "code", "run_tasks", "orchestrate", "websearch",
                        "webfetch", "search_history", "schedule_task",
                        "memory", "load_skill"),
      "内置工具顺序固定（新增一律追加，不改既有前缀）")
check(S._TOOL_ORDER[-1] == "load_skill" and "search_history" in S._TOOL_ORDER,
      "新工具插在 load_skill 之前，保证身份指纹与 tools= 顺序一致")
check('active_tool_names.append("load_skill")' in srv,
      "load_skill 仍由 skills_ctx 在末尾追加（两处顺序才不会错位）")
check('"search_history": search_history_tool_schema' in srv, "schema_by_name 已注册")
check('"search_history": TOOLS_CONFIG.get("search_history") or {}' in srv,
      "cfg_by_name 已注册（否则 effective_tools 会 KeyError）")
check('elif path == "/api/session/archive":' in srv, "POST 路由已挂归档接口")
check('elif path == "/api/session/unarchive":' in srv, "POST 路由已挂取消归档接口")
check("def _handle_session_archive(self):" in srv, "归档 handler 存在")
check("def _handle_session_unarchive(self):" in srv, "取消归档 handler 存在")
check("build_archive_summary(sess)" in srv, "归档时后端自动生成摘要")
check("search_history_tool_schema" in srv, "server.py 导入了工具 schema")

cfg = src("app/config.py")
check("search_history" in C._TOOL_FIELD_SCHEMA, "字段白名单含 search_history")
check(C._TOOL_FIELD_SCHEMA["search_history"]["max_results"] == ("int", (1, 20)),
      "max_results 钳制与 run_search_history 一致")
check(C._DEFAULT_TOOLS["search_history"]["enabled"] is True,
      "服务端默认开启历史检索（用户要的能力默认可用）")
check('"search_history": {' in cfg, "默认配置段存在")

js = _read_app_js()
check("search_history: {" in js, "前端 TOOL_META 有历史检索卡片")
check('"search_history"' in js.split("const DEFAULT_ON", 1)[-1].split("]", 1)[0],
      "前端 DEFAULT_ON 默认打开该开关（否则 getToolStates 恒为 false）")
check("setSessionArchived" in js, "前端有归档/取消归档入口")
check("sess-arch-head" in js, "前端有已归档分组")
check("const live = all.filter((s) => !s.archived);" in js,
      "常规列表过滤掉已归档会话")
check("sessionMatches" in js, "搜索可命中归档摘要")
check('"/api/session/" + (doArchive ? "archive" : "unarchive")' in js,
      "前端调用新接口")
check("!s.archived" in js and "async function loadTree()" in js,
      "刷新页面不自动选中已归档会话")

css = src("static/styles.css")
check(".sess-arch-head" in css and ".sess-summary" in css,
      "归档分组与摘要样式已落地")

print()
print(f"=== 全部通过：{PASS} 项断言 ===")
