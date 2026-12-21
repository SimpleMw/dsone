"""工作空间 → 数据目录 → 会话容器 → 会话 三层存储的纯逻辑测试（无需真实模型 / smolagents）。

布局（工作空间 = 一个文件夹地址）：
    未指定 -> 默认工作空间就是 ~/.dsone/ 本身；
    指定   -> <用户文件夹>/.dsone/ 为数据目录。
    会话容器 = 数据目录下的 sessions/ 一层；
    会话 = sessions/ 里一个以「当前时间」命名的文件夹，内含
    .workspace.json（会话元信息）/ context.json / agent-history.json / 产物。
    旧版直接放在数据目录下的会话不再识别（不兼容、不迁移）。

用 managed python 运行：
    python scripts/test_projects_api.py
"""
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import workspace, prompt, config  # noqa: E402

# 用临时目录隔离，不污染真实 ~/.dsone
_TMP = tempfile.mkdtemp(prefix="dsone_test_")
_EXT = tempfile.mkdtemp(prefix="dsone_ext_")
_RAW = tempfile.mkdtemp(prefix="dsone_raw_")
workspace.PROJECTS_ROOT = _TMP
workspace.WS_REGISTRY_PATH = os.path.join(_TMP, "registry.json")

_SID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(_\d+)?$")


def check(cond, msg):
    if not cond:
        raise AssertionError("FAIL: " + msg)
    print("ok -", msg)


# ================= 1. 默认工作空间（不指定地址） =================
p = workspace.create_project()
check(os.path.abspath(p["path"]) == os.path.abspath(_TMP),
      "未指定地址 -> 默认工作空间就是 ~/.dsone 本身")
check(p["external"] is False, "默认工作空间 external=False")
check(p["name"] == os.path.basename(_TMP),
      f"默认工作空间名=容器文件夹名（{p['name']}；真实 ~/.dsone 即显示 .dsone）")
# 幂等：再创建一次还是同一个工作空间
p2 = workspace.create_project()
check(os.path.abspath(p2["path"]) == os.path.abspath(p["path"]),
      "重复创建默认工作空间是幂等的")

up = workspace.update_project(p["path"], name="我的默认空间",
                              system_prompt="你是测试助手",
                              files=[{"name": "a.txt", "path": "/x/a.txt", "size": 10}])
check(up["name"] == "我的默认空间", "改名生效（存登记表）")
check(up["system_prompt"] == "你是测试助手", "系统提示词生效")
gp2 = workspace.get_project(p["path"])
check(gp2["system_prompt"] == "你是测试助手", "更新后读取一致")

# ================= 2. 外部工作空间（指定文件夹地址） =================
with open(os.path.join(_EXT, "用户文件.txt"), "w", encoding="utf-8") as f:
    f.write("这是用户在工作空间文件夹里的自有文件，绝不能被删掉。")

e = workspace.create_project(root=_EXT)
check(e["external"] is True, "外部工作空间 external=True")
check(os.path.isdir(os.path.join(_EXT, ".dsone")), "指定文件夹内创建了 .dsone/ 容器")
check(os.path.isfile(os.path.join(_EXT, "用户文件.txt")), "创建工作空间不影响用户文件")
check(e["name"] == os.path.basename(_EXT), f"外部工作空间名=文件夹名（{e['name']}）")
reg = workspace._read_registry()
check(any(os.path.abspath(x["path"]) == os.path.abspath(_EXT) for x in reg),
      "外部工作空间已登记到 registry")
e2 = workspace.create_project(root=_EXT)
check(os.path.abspath(e2["path"]) == os.path.abspath(e["path"]), "重复打开同一地址是幂等的")

lst = workspace.list_projects()
paths = {os.path.abspath(x["path"]) for x in lst}
check(os.path.abspath(_TMP) in paths and os.path.abspath(_EXT) in paths,
      "list_projects 同时含默认与外部工作空间")

# ================= 3. 会话 = sessions/ 容器里按时间命名的文件夹 =================
s1 = workspace.create_session(e["path"], "会话一")
check(_SID_RE.match(s1["id"]) is not None, f"会话文件夹名=当前时间（{s1['id']}）")
sf = os.path.join(_EXT, ".dsone", "sessions", s1["id"])
check(os.path.isdir(sf), "会话文件夹在 <root>/.dsone/sessions/ 下")
check(os.path.isdir(os.path.join(_EXT, ".dsone", "sessions")), "数据目录下创建了 sessions/ 中间层")
check(not os.path.isdir(os.path.join(_EXT, ".dsone", s1["id"])),
      "旧位置 .dsone/<sid>/ 没有会话（新结构不往旧位置写）")
check(os.path.isfile(os.path.join(sf, ".workspace.json")), "会话文件夹内含 .workspace.json")
check(os.path.isfile(os.path.join(sf, "context.json")), "会话文件夹内含 context.json")
check(bool(s1["folder"]), "create_session 返回 folder")

# 同一秒内再建：自动加序号不冲突
s2 = workspace.create_session(e["path"])
check(s2["id"] != s1["id"], "同秒新建会话不冲突（_2 序号）")

# 未命名时：显示名回落为首条用户消息（s2 未命名 -> "新会话"）
sfB = os.path.join(_EXT, ".dsone", "sessions", s2["id"])
workspace.save_context(sfB, [{"id": "m1", "role": "user", "content": "帮我看看这个指标"}])
ss = workspace.list_sessions(e["path"])
byname = {x["id"]: x for x in ss}
check(byname[s2["id"]]["name"] == "帮我看看这个指标",
      f"未命名会话自动取首条消息为名（{byname[s2['id']]['name']}）")
check(byname[s1["id"]]["name"] == "会话一", "显式命名的会话不受自动标题影响")
check(len(ss) == 2, f"list_sessions 共2个（实际 {len(ss)}）")

# 旧数据不兼容：旧位置 .dsone/<sid>/ 里的会话不再被识别（文件夹原样保留）
_legacy = os.path.join(_EXT, ".dsone", "2020-01-01_00-00-00")
os.makedirs(_legacy, exist_ok=True)
with open(os.path.join(_legacy, "context.json"), "w", encoding="utf-8") as f:
    f.write('{"session_id": "legacy", "messages": []}')
check(len(workspace.list_sessions(e["path"])) == 2,
      "旧位置 .dsone/<sid>/ 的会话不再列出（不兼容旧数据）")
check(os.path.isdir(_legacy), "旧会话文件夹仍留在磁盘（不自动删除）")

# 重命名 -> 写回 .workspace.json
workspace.rename_session(e["path"], s1["id"], "自定义名")
import json as _json
meta = _json.load(open(os.path.join(sf, ".workspace.json"), encoding="utf-8"))
check(meta["name"] == "自定义名", "重命名写入 .workspace.json")
check(workspace.get_session(e["path"], s1["id"])["name"] == "自定义名", "get_session 读到新名")
check(workspace.get_project(e["path"])["session_count"] == 2, "session_count=2")

# ================= 4. resolve_session =================
pm, sf1, sm = workspace.resolve_session(e["path"], s1["id"])
check(sm["id"] == s1["id"], "resolve 恢复已有会话")
check(os.path.isdir(sf1), "resolve 返回的会话文件夹存在")
pm2, sf2, sm2 = workspace.resolve_session(e["path"], None)
check(sm2["id"] != s1["id"], "resolve 新建会话")
# 未初始化的文件夹：就地创建 .dsone/sessions 容器
check(not os.path.isdir(os.path.join(_RAW, ".dsone")), "原始文件夹初始无 .dsone")
pm3, sf3, sm3 = workspace.resolve_session(_RAW, None)
check(os.path.isdir(os.path.join(_RAW, ".dsone")), "resolve 在指定文件夹里创建了 .dsone")
check(os.path.isdir(os.path.join(_RAW, ".dsone", "sessions")), "resolve 创建了 sessions/ 中间层")
check(os.path.isdir(sf3), "新会话文件夹已创建")
# 未指定则回落默认工作空间
pm4, sf4, sm4 = workspace.resolve_session(None, None)
check(os.path.abspath(pm4["path"]) == os.path.abspath(_TMP), "未指定 -> 默认 ~/.dsone")
check(os.path.abspath(os.path.dirname(sf4)) ==
      os.path.abspath(os.path.join(_TMP, "sessions")),
      "未指定项目/会话 -> 会话仍落在默认工作空间的 sessions/ 层")

# 旧单层结构（~/chat_workspaces）已彻底移除，接口校验改走新体系
check(not hasattr(config, "WORKSPACES_ROOT"), "WORKSPACES_ROOT 常量已移除")
check(not hasattr(workspace, "resolve_workspace"), "旧 resolve_workspace 已移除")
check(not hasattr(workspace, "is_workspace"), "旧 is_workspace 已移除")
check(workspace.is_valid_workspace_root(p["path"]), "默认工作空间根通过新校验")
check(workspace.is_valid_workspace_root(e["path"]), "外部工作空间根通过新校验")
check(not workspace.is_valid_workspace_root(os.path.join(_TMP, "不存在的目录")),
      "任意目录被新校验拒绝")

# ================= 5. 会话 folder 复用 save/load/archive =================
loaded = workspace.load_context(sfB)
check(loaded["messages"][0]["content"] == "帮我看看这个指标", "save/load 上下文")
hid, hname = workspace.archive_context(sfB)
arch = workspace.load_context(sfB)
check(arch["messages"] == [], "归档后新上下文为空")
check(os.path.isfile(os.path.join(sfB, hname)), "归档文件存在")
# 产物直接落在会话文件夹
with open(os.path.join(sfB, "报表.html"), "w", encoding="utf-8") as f:
    f.write("<html></html>")
check(os.path.isfile(os.path.join(sfB, "报表.html")), "会话产物可落在会话文件夹内")

# ================= 6. build_project_system_prompt =================
full = prompt.build_project_system_prompt("全局设定X", gp2)
check("全局设定X" in full, "含全局")
check("你是测试助手" in full, "含工作空间提示词")
check("/x/a.txt" in full, "含挂载文件")
no_proj = prompt.build_project_system_prompt("全局设定X", None)
check(no_proj == "全局设定X", "无工作空间时返回base")

# ================= 7. 删除 =================
check(workspace.delete_session(e["path"], s1["id"]), "删除会话")
# 删除外部工作空间：只删 .dsone，用户文件必须保留
check(workspace.delete_project(e["path"]), "删除外部工作空间")
check(not os.path.isdir(os.path.join(_EXT, ".dsone")), "外部工作空间的 .dsone 已删")
check(os.path.isfile(os.path.join(_EXT, "用户文件.txt")), "★ 用户自有文件未被误删")
check(not any(os.path.abspath(x["path"]) == os.path.abspath(_EXT)
              for x in workspace._read_registry()), "registry 已移除该地址")
# 删除默认工作空间：清空其中全部会话，容器本身保留
workspace.create_session(p["path"])
check(len(workspace.list_sessions(p["path"])) >= 1, "默认工作空间有会话")
check(workspace.delete_project(p["path"]), "删除默认工作空间")
check(os.path.isdir(_TMP), "默认容器目录保留")
check(workspace.list_sessions(p["path"]) == [], "默认工作空间会话已清空")

# 清理
for d in (_TMP, _EXT, _RAW):
    shutil.rmtree(d, ignore_errors=True)

print("\nALL PASSED")
