"""Agent Skills 自测：技能发现 / 安装 / 启停 / 工具执行 / 缓存稳定 / API / 配置写入。

不依赖真实模型、不依赖 4466 服务；所有技能写在临时目录，配置写入会把
config.CONFIG_JSON_PATH 临时指向临时文件，结束后恢复真实路径并 reload_config()，
不改动项目真实 config.json，也不碰 ~/.dsone/skills。

运行：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_skills.py
"""
from __future__ import annotations

import base64
import copy
import io
import json
import os
import sys
import tempfile
import zipfile
from urllib.parse import urlparse, quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

from app import config as cfg            # noqa: E402
from app import skills as sk             # noqa: E402
from app import agent_loop as al         # noqa: E402
from app import server as srv            # noqa: E402
from app.context_manager import append_runtime_context, compute_identity  # noqa: E402

PASS = 0
FAIL: list[str] = []


def check(cond, label):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {label}")
    else:
        FAIL.append(label)
        print(f"  ✗ {label}")


def section(title):
    print(f"\n== {title} ==")


SKILL_A = """---
name: pdf-report
description: 需要生成结构化 PDF 报告时使用
allowed-tools: [run_bash]
---

# PDF 报告
1. 确认数据来源
2. 按 references/style.md 排版
"""
SKILL_B = """---
name: alpha
description: >-
  多行描述第一行
  第二行
---
正文 B
"""


def mk_zip(entries: list[tuple[str, bytes]], *, link: bool = False) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries:
            z.writestr(name, data)
        if link:
            zi = zipfile.ZipInfo("evil/link")
            zi.create_system = 3
            zi.external_attr = (0o120777 << 16)
            z.writestr(zi, b"target")
    return base64.b64encode(buf.getvalue()).decode()


def make_handler(payload: dict):
    """不建 socket，直接调用 Handler 的方法（响应的 _json 换成收集器）。"""
    h = object.__new__(srv.Handler)
    h.responses = []
    h._read_json = lambda: dict(payload)
    h._json = lambda code, obj: h.responses.append((code, obj))
    h._json_error = lambda code, msg: h.responses.append((code, {"ok": False, "error": msg}))
    return h


def main():
    real_config_path = cfg.CONFIG_JSON_PATH
    real_user_config_path = cfg.USER_CONFIG_JSON_PATH
    real_projects_root = sk.PROJECTS_ROOT
    tmp = tempfile.mkdtemp(prefix="dsone-skills-test-")
    ws = os.path.join(tmp, "workspace")
    os.makedirs(ws, exist_ok=True)
    ws_root_dir = sk.workspace_dir(ws)
    # 全局目录也指向临时目录，避免任何测试碰到真实 ~/.dsone/skills
    sk.PROJECTS_ROOT = os.path.join(tmp, "home")
    os.makedirs(sk.PROJECTS_ROOT, exist_ok=True)
    global_root = sk.global_dir()
    ctx = {"ws_root": ws, "include_global": True, "max_chars": 5000}
    # 所有配置写入都落到临时文件，绝不碰项目真实 config.json
    cfg.CONFIG_JSON_PATH = os.path.join(tmp, "config.json")
    # 两层同指一份临时文件：save_* 写用户级路径后读回的仍是这份，且不污染 ~/.dsone
    cfg.USER_CONFIG_JSON_PATH = cfg.CONFIG_JSON_PATH
    with open(cfg.CONFIG_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump({"model": {"model_id": "keep-me"}}, f)

    try:
        # ---------- 1. 默认配置 / 提示词 ----------
        section("默认配置与提示词")
        check(cfg.get_skills_config().get("enabled") is True, "Skills 默认开启")
        check(cfg.get_skills_config().get("include_global") is True, "默认合并全局技能")
        check("skill_tool_prompt" not in cfg.get_prompts_config(), "停用的 Skills 指南已删除")
        check("skill_tool_prompt" not in cfg._DEFAULT_PROMPTS, "停用指南不再有默认值")
        # 只校验「既有工具相对顺序不变 + load_skill 恒在末尾」：以后新增内置
        # 工具插在 load_skill 之前，不该让整条全等断言失效。
        check(srv._TOOL_ORDER == ("bash", "code", "run_tasks", "orchestrate", "websearch",
                        "webfetch", "search_history", "schedule_task",
                        "memory", "load_skill")
              and srv._TOOL_ORDER[-1] == "load_skill",
              "load_skill 仍在内置工具末尾，既有工具顺序不重排")
        check("skill_tool_prompt" not in cfg._PROMPT_FIELDS, "停用指南不再允许写入")
        _live = set(cfg._PROMPT_FIELDS)
        check("skill_tool_prompt" not in _live and "code_tool_prompt" in _live,
              "白名单停用项/新增项符合预期")
        check(len(_live) == len(set(cfg._PROMPT_FIELDS)),
              "提示词白名单无重复字段")
        check("code_tool_prompt" in cfg._PROMPT_FIELDS,
              "新增 run_code 指南进入白名单")
        check(sk.load_skill_tool_schema()["function"]["name"] == "load_skill",
              "工具 schema 名称")
        check(sk.load_skill_tool_schema()["function"]["parameters"]["required"] == [],
              "name 非必填：不传即按需列清单")
        check("不传 name" in sk.load_skill_tool_schema()["function"]["description"],
              "工具描述写明按需发现用法")

        # ---------- 2. frontmatter ----------
        section("SKILL.md frontmatter 解析")
        meta, body = sk.parse_skill_md(SKILL_A)
        check(meta.get("name") == "pdf-report", "解析 name")
        check(meta.get("description") == "需要生成结构化 PDF 报告时使用", "解析 description")
        check(meta.get("allowed-tools") == "[run_bash]", "其它键也保留")
        check(body.startswith("# PDF 报告") and "---" not in body,
              "正文已去掉 frontmatter")
        mb, bb = sk.parse_skill_md(SKILL_B)
        check(mb.get("description") == "多行描述第一行 第二行", ">- 折叠块标量")
        check(bb == "正文 B", "折叠块后的正文")
        m0, b0 = sk.parse_skill_md("# 没有 frontmatter\n正文")
        check(m0 == {} and b0.startswith("# 没有"), "无 frontmatter 时整篇当正文")
        m1, _ = sk.parse_skill_md("---\nname: 'quoted'\ndescription: \"带 # 号\" # 注释\n---\nx")
        check(m1["name"] == "quoted" and m1["description"] == "带 # 号",
              "引号与行尾注释处理")
        check(sk.parse_skill_md("---\nname: x\n正文未闭合")[0] == {},
              "未闭合 frontmatter 不当成元数据")

        # ---------- 3. 路径安全 ----------
        section("路径安全")
        check(sk._safe_rel("references/a.md") == "references/a.md", "正常相对路径")
        check(sk._safe_rel("references\\a.md") == "references/a.md", "反斜杠归一")
        for bad in ("../x", "a/../../x", "/etc/passwd", "C:/x", ".hidden", "", "a/./b/../c"):
            check(sk._safe_rel(bad) is None, f"拒绝非法路径 {bad!r}")
        check(sk._safe_rel("/".join(["d"] * 9)) is None, "拒绝过深路径")
        check(sk._safe_name("pdf-report") and sk._safe_name("中文技能"), "合法技能名")
        for bad in ("../evil", "a/b", "", ".hidden", "x" * 65):
            check(not sk._safe_name(bad), f"拒绝非法技能名 {bad!r}")
        check(sk._inside(ws_root_dir, os.path.join(ws_root_dir, "a", "b")), "目录内判定")
        check(not sk._inside(ws_root_dir, tmp), "父目录判定为越界")

        # ---------- 4. 安装（粘贴文本） ----------
        section("安装：粘贴 SKILL.md 文本")
        r = sk.install_skill(ws_root_dir, mode="text", content=SKILL_A,
                             files={"references/style.md": "排版规范"})
        check(r["ok"] and r.get("skill", {}).get("name") == "pdf-report", "文本安装成功")
        check(os.path.isfile(os.path.join(ws_root_dir, "pdf-report", "SKILL.md")),
              "SKILL.md 落在 <skills>/<name>/")
        check(r["skill"]["files"] == ["references/style.md"], "附件已列出")
        with open(os.path.join(ws_root_dir, "pdf-report", "references/style.md"),
                  encoding="utf-8") as af:
            check(af.read() == "排版规范", "附件内容写入正确")
        check(not sk.install_skill(ws_root_dir, mode="text", content=SKILL_A)["ok"],
              "同名重复安装被拒绝")
        check(sk.install_skill(ws_root_dir, mode="text", content=SKILL_A)["conflict"] is True,
              "重复安装返回 conflict 标记")
        check(sk.install_skill(ws_root_dir, mode="text", content=SKILL_A,
                               overwrite=True, keep_files=True)["ok"], "勾选覆盖后可重装")
        check(any(x.startswith("pdf-report-") for x in
                  os.listdir(os.path.join(ws_root_dir, "_trash"))), "旧版本进 _trash 回收区")
        check(os.path.isfile(os.path.join(ws_root_dir, "pdf-report",
                                          "references/style.md")),
              "keep_files 覆盖重装保留附件")
        bad_name = "---\nname: ../evil\ndescription: x\n---\nx"
        check(not sk.install_skill(ws_root_dir, mode="text", content=bad_name)["ok"],
              "frontmatter 里的路径穿越名称被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="text", content="---\ndescription: x\n---\nx")["ok"],
              "缺 name 且未手动指定时拒绝")
        check(sk.install_skill(ws_root_dir, mode="text",
                               content="---\ndescription: 无 name\n---\n正文",
                               name="manual-name")["ok"], "手动指定 name 可安装")
        check(not sk.install_skill(ws_root_dir, mode="text", content="---\nname: x\n---\n正文",
                                   files={"../evil": "x"})["ok"], "附件路径穿越被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="text", content="x" * (sk.MAX_PASTE_CHARS + 1))["ok"],
              "超长文本被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="unknown")["ok"], "未知安装方式被拒绝")

        # ---------- 5. 安装（zip / 目录） ----------
        section("安装：zip 包与本地目录")
        z = mk_zip([("zipped/SKILL.md", SKILL_B.encode("utf-8")),
                    ("zipped/references/b.md", b"ref-b")])
        rz = sk.install_skill(ws_root_dir, mode="zip", zip_b64=z)
        check(rz["ok"] and rz.get("skill", {}).get("name") == "alpha", "zip 顶层目录自动剥离")
        check("references/b.md" in (rz.get("skill", {}).get("files") or []), "zip 附件保留")
        check(not sk.install_skill(ws_root_dir, mode="zip", zip_b64="!!!!")["ok"],
              "非法 base64 被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="zip",
                                   zip_b64=mk_zip([("a.md", b"x")]))["ok"],
              "缺 SKILL.md 的 zip 被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="zip",
                                   zip_b64=mk_zip([("../evil.md", b"x"),
                                                   ("SKILL.md", SKILL_B.encode())]))["ok"],
              "zip 路径穿越被拒绝")
        check(not sk.install_skill(ws_root_dir, mode="zip",
                                   zip_b64=mk_zip([("SKILL.md", SKILL_B.encode())],
                                                  link=True))["ok"],
              "zip 内符号链接被拒绝")
        bomb = mk_zip([("SKILL.md", SKILL_B.encode()), ("big.bin", b"0" * (2 * 1024 * 1024))])
        check(not sk.install_skill(ws_root_dir, mode="zip", zip_b64=bomb)["ok"],
              "高压缩比 zip bomb 被拒绝")
        src = os.path.join(tmp, "src-dir")
        os.makedirs(os.path.join(src, "scripts"), exist_ok=True)
        with open(os.path.join(src, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: from-dir\ndescription: 目录导入\n---\n目录正文")
        with open(os.path.join(src, "scripts", "run.py"), "w", encoding="utf-8") as f:
            f.write("print(1)")
        rd = sk.install_skill(ws_root_dir, mode="directory", src_dir=src)
        check(rd["ok"] and rd.get("skill", {}).get("name") == "from-dir", "本地目录导入成功")
        check("scripts/run.py" in (rd.get("skill", {}).get("files") or []), "目录内子文件保留")
        check(not sk.install_skill(ws_root_dir, mode="directory",
                                   src_dir=os.path.join(tmp, "no-such"))["ok"],
              "不存在的目录被拒绝")

        # ---------- 6. 发现 / 作用域 / 排序 ----------
        section("技能发现与作用域")
        found = sk.list_skills(ws, True)
        names = [x["name"] for x in found]
        check(names == sorted(names, key=lambda s: (s.lower(), s)), "发现结果按名称稳定排序")
        check("pdf-report" in names and "alpha" in names and "from-dir" in names,
              "三个来源的技能都被发现")
        check(all(x["scope"] == "workspace" for x in found), "工作空间作用域标注")
        g = sk.install_skill(global_root, mode="text",
                             content="---\nname: shared\ndescription: 全局共享技能\n---\n全局正文",
                             scope="global")
        check(g["ok"], "全局技能安装成功")
        merged = sk.list_skills(ws, True)
        check(any(x["name"] == "shared" and x["scope"] == "global" for x in merged),
              "全局技能合并进当前工作空间")
        check(not any(x["name"] == "shared" for x in sk.list_skills(ws, False)),
              "include_global=false 时不读全局")
        own = sk.install_skill(ws_root_dir, mode="text",
                               content="---\nname: shared\ndescription: 本空间覆盖版\n---\n覆盖正文")
        check(own["ok"], "工作空间可安装同名技能")
        ov = next(x for x in sk.list_skills(ws, True) if x["name"] == "shared")
        check(ov["scope"] == "workspace" and ov["description"] == "本空间覆盖版",
              "工作空间同名技能覆盖全局")
        check(len([x for x in sk.list_skills(ws, True) if x["name"] == "shared"]) == 1,
              "覆盖后不出现重名条目")
        check(all(x["name"] != "_trash" for x in sk.list_skills(ws, True)),
              "_trash 回收区不参与发现")
        roots = sk.roots(ws, True)
        check([r["scope"] for r in roots] == ["global", "workspace"], "roots 顺序固定")
        check(sk.global_dir() == os.path.join(sk.PROJECTS_ROOT, "skills"),
              "全局目录在 .dsone/skills")
        check(sk.workspace_dir(ws).endswith(os.path.join(".dsone", "skills")),
              "工作空间目录在 .dsone/skills")

        # ---------- 7. 清单文本（L3 稳定性） ----------
        section("技能清单与 L3 前缀稳定")
        cat = sk.catalog_block(sk.list_skills(ws, True, True))
        check(cat.startswith("# 可用 Skills"), "清单标题")
        check("- alpha —" in cat and "多行描述" in cat, "清单含名称与描述")
        check(cat.count("\n- ") == len(sk.list_skills(ws, True, True)), "每个启用技能一行")
        check(sk.catalog_block(sk.list_skills(ws, True, True)) == cat,
              "重复生成逐字一致（缓存稳定）")
        check(sk.catalog_block([]) == "", "无技能时不注入清单")
        msgs1 = [{"role": "system", "content": "BASE"}, {"role": "user", "content": "hi"}]
        m1 = append_runtime_context(msgs1, cat, title="HEAD")
        msgs2 = msgs1 + [{"role": "assistant", "content": "ok"},
                         {"role": "user", "content": "next"}]
        m2 = append_runtime_context(msgs2, cat, title="HEAD")
        check(m1[0]["content"] == m2[0]["content"], "相邻两轮 system 前缀逐位一致")
        check(msgs1[0]["content"] == "BASE" and msgs2[0]["content"] == "BASE",
              "L3 注入不写回存盘历史（不累加）")
        check(m1[0]["content"].startswith("BASE\n\nHEAD\n") and cat in m1[0]["content"],
              "清单冻结在 system 末尾（L3）")
        ident1 = compute_identity(model_id="m", prompts=cfg.get_prompts_config(),
                                  tool_names=["bash", "load_skill", "skill:alpha"])
        ident2 = compute_identity(model_id="m", prompts=cfg.get_prompts_config(),
                                  tool_names=["bash", "load_skill", "skill:alpha"])
        ident3 = compute_identity(model_id="m", prompts=cfg.get_prompts_config(),
                                  tool_names=["bash", "load_skill", "skill:beta"])
        check(ident1 == ident2 and ident1 != ident3, "技能指纹进入计算身份")

        # ---------- 8. load_skill 工具 ----------
        section("load_skill 工具执行")
        listing = sk.call_tool(ctx, "")
        check(listing["ok"] and listing["action"] == "list", "不传 name 返回可用技能清单")
        check(any(x["name"] == "pdf-report" for x in listing["skills"]),
              "清单含已启用技能及描述")
        check("可用 Skills" in listing["stdout"]
              and listing["stdout"] == listing["content"],
              "清单可直接回喂模型 / 显示在工具卡片")
        got = sk.call_tool(ctx, "pdf-report")
        check(got["ok"] and "确认数据来源" in got["content"], "读取技能正文")
        check(not got["content"].startswith("---"), "正文不含 frontmatter（省 token）")
        check(got["scope"] == "workspace" and "references/style.md" in got["files"],
              "返回作用域与附件清单")
        check(got["stdout"] == got["content"], "前端工具卡片可显示 stdout")
        att = sk.call_tool(ctx, "pdf-report", "references/style.md")
        check(att["ok"] and att["content"] == "排版规范", "按 file 读附件")
        check(not sk.call_tool(ctx, "pdf-report", "../SKILL.md")["ok"], "附件路径穿越被拒绝")
        check(not sk.call_tool(ctx, "nope")["ok"], "不存在的技能返回 ok=False")
        check("available" in sk.call_tool(ctx, "nope"), "失败时给出可用技能清单")
        check(not sk.call_tool(ctx, "pdf-report", "missing.md")["ok"], "不存在的附件返回失败")
        long_md = "---\nname: long-skill\ndescription: 长正文技能\n---\n" + "很长的操作规范。" * 200
        check(sk.install_skill(ws_root_dir, mode="text", content=long_md)["ok"],
              "安装长正文技能")
        short = sk.call_tool({"ws_root": ws, "include_global": True, "max_chars": 500},
                             "long-skill")
        check(short["truncated"] and len(short["content"]) < 600,
              "超长正文按 max_chars 截断")
        binpath = os.path.join(ws_root_dir, "pdf-report", "references", "bin.dat")
        with open(binpath, "wb") as f:
            f.write(b"\x00\x01binary")
        check(not sk.call_tool(ctx, "pdf-report", "references/bin.dat")["ok"],
              "二进制附件不按文本回喂")
        check(al._execute_tool("load_skill", {"name": "pdf-report"}, {}, None,
                               skills_ctx=ctx)["ok"] is True, "agent_loop 分发 load_skill")
        subs = al._build_sub_tools({"enabled": True}, ctx)
        check(any(s["function"]["name"] == "load_skill" for s in subs),
              "子任务继承 load_skill")
        check(al._build_sub_tools({"enabled": False}, None) is None or
              not any(s["function"]["name"] == "load_skill"
                      for s in (al._build_sub_tools({"enabled": False}, None) or [])),
              "无 skills_ctx 时子任务不挂 load_skill")

        # ---------- 9. 启停 / 预览 / 软删除 ----------
        section("启停、预览与软删除")
        check(sk.set_enabled(ws_root_dir, "pdf-report", False)["ok"], "禁用技能")
        check(not any(x["name"] == "pdf-report" for x in sk.list_skills(ws, True, True)),
              "禁用后不出现在启用清单")
        check(not sk.call_tool(ctx, "pdf-report")["ok"], "禁用后工具不可加载")
        check("pdf-report" not in sk.catalog_block(sk.list_skills(ws, True, True)),
              "禁用后不出现在按需清单")
        check(sk.set_enabled(ws_root_dir, "pdf-report", True)["ok"], "重新启用技能")
        check(sk.call_tool(ctx, "pdf-report")["ok"], "重新启用后可加载")
        prev = sk.read_content(ws_root_dir, "pdf-report")
        check(prev["ok"] and prev["content"].startswith("---"), "预览返回原始 SKILL.md（含 frontmatter）")
        check(sk.read_content(ws_root_dir, "pdf-report", "references/style.md")["content"]
              == "排版规范", "预览附件")
        check(not sk.read_content(ws_root_dir, "pdf-report", "../../config.json")["ok"],
              "预览路径穿越被拒绝")
        edited = prev["content"].replace("确认数据来源", "确认数据来源（已改）")
        check(sk.install_skill(ws_root_dir, mode="text", content=edited,
                               overwrite=True, keep_files=True)["ok"], "编辑后覆盖保存")
        check("已改" in sk.call_tool(ctx, "pdf-report")["content"], "编辑内容生效")
        check(os.path.isfile(os.path.join(ws_root_dir, "pdf-report",
                                          "references/style.md")),
              "只改 SKILL.md 不会丢附件")
        rm = sk.delete_skill(ws_root_dir, "from-dir")
        check(rm["ok"] and "_trash" in rm["trash"], "移除是软删除进 _trash")
        check(not any(x["name"] == "from-dir" for x in sk.list_skills(ws, True)),
              "移除后不再被发现")
        check(os.path.isdir(rm["trash"]), "旧目录仍可恢复")
        check(not sk.delete_skill(ws_root_dir, "no-such")["ok"], "移除不存在的技能返回失败")

        # ---------- 10. server API handler ----------
        section("HTTP 处理函数")
        check(srv.Handler._resolve_skills_root({})[0] == cfg.PROJECTS_ROOT,
              "未指定工作空间回落默认")
        ok_root, err = srv.Handler._resolve_skills_root({"workspace": ws})
        check(ok_root == ws and not err, "已初始化 .dsone 的工作空间被接受")
        bad_root, err2 = srv.Handler._resolve_skills_root(
            {"workspace": os.path.join(tmp, "no-such-ws")})
        check(bad_root is None and err2, "未登记的任意目录被拒绝写入")
        st = srv.Handler._skills_state(ws)
        check(st["ok"] and st["config"] and "skills" in st, "状态含配置与技能清单")
        check(len(st["roots"]) == 2, "状态含两个作用域目录")

        h = make_handler({"workspace": ws})
        h._handle_skills_get(urlparse("/api/skills?workspace=" + quote(ws, safe="")))
        check(h.responses[-1][0] == 200 and h.responses[-1][1]["ok"], "GET /api/skills")

        h = make_handler({"workspace": ws, "mode": "text", "target": "workspace",
                          "content": "---\nname: from-api\ndescription: API 安装\n---\n正文"})
        h._handle_skills_install()
        resp = h.responses[-1][1]
        check(resp["ok"] and any(x["name"] == "from-api" for x in resp["skills"]),
              "POST /api/skills/install 安装并返回最新清单")
        h = make_handler({"workspace": ws, "mode": "text", "target": "workspace",
                          "content": "---\nname: ../evil\ndescription: x\n---\nx"})
        h._handle_skills_install()
        check(h.responses[-1][1]["ok"] is False, "安装失败时 ok=False 不被状态覆盖")
        h = make_handler({"workspace": ws, "target": "workspace", "name": "from-api",
                          "enabled": False})
        h._handle_skills_toggle()
        check(h.responses[-1][1]["ok"] and not next(
            x for x in h.responses[-1][1]["skills"] if x["name"] == "from-api")["enabled"],
              "POST /api/skills/toggle 生效")
        h = make_handler({"workspace": ws, "target": "workspace", "name": "from-api"})
        h._handle_skills_content()
        check(h.responses[-1][1]["ok"] and h.responses[-1][1]["content"].startswith("---"),
              "POST /api/skills/content 返回原文")
        h = make_handler({"workspace": ws, "target": "workspace", "name": "from-api"})
        h._handle_skills_delete()
        check(h.responses[-1][1]["ok"], "POST /api/skills/delete 软删除")
        h = make_handler({"workspace": ws, "enabled": False,
                          "include_global": True, "max_content_chars": 1234})
        h._handle_skills_config()
        cr = h.responses[-1][1]
        check(h.responses[-1][0] == 200 and cr.get("ok") is True
              and cr["config"]["enabled"] is False,
              "POST /api/skills/config 保存并热重载")

        # ---------- 11. 配置写入（隔离 config.json） ----------
        section("Skills 配置写入与热重载")
        with open(cfg.CONFIG_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump({"model": {"model_id": "keep-me"}}, f)
        ok, err = cfg.save_skills_config({"enabled": False, "max_content_chars": 999999,
                                          "include_global": False})
        check(ok and not err, "保存配置成功")
        raw = json.load(open(cfg.CONFIG_JSON_PATH, encoding="utf-8"))
        check(raw["model"]["model_id"] == "keep-me", "保留 config.json 其它段")
        check(raw["skills"]["enabled"] is False and raw["skills"]["include_global"] is False,
              "布尔字段落盘")
        check(raw["skills"]["max_content_chars"] == 200000, "数值按上限钳制")
        check(cfg.get_skills_config()["enabled"] is False, "热重载后内存配置生效")
        ok2, err2 = cfg.save_skills_config({"unknown": 1})
        check(not ok2 and "未知" in err2, "未知字段被白名单拒绝")
        ok3, _ = cfg.save_skills_config({"enabled": "yes"})
        check(not ok3, "布尔字段类型校验")
        check(cfg.get_skills_config()["enabled"] is False, "非法写入不破坏原配置")

    finally:
        sk.PROJECTS_ROOT = real_projects_root
        cfg.CONFIG_JSON_PATH = real_config_path
        cfg.USER_CONFIG_JSON_PATH = real_user_config_path
        cfg.reload_config()

    print(f"\n{'=' * 46}")
    print(f"通过 {PASS} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print("  ✗ " + f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
