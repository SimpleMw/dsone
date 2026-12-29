# -*- coding: utf-8 -*-
"""配置分层回归：~/.dsone/config.json 生效、项目根 config.json 只读兜底。

覆盖用户 2026-11-15 提出的两层语义：
  * Agent 工具（以及其它设置面板）保存时在 .dsone 中创建 config.json；
  * 之后启动优先加载它，不存在才回落项目根 config.json；
  * 首次保存必须把项目根配置**完整复制成基底**，否则只提交 tools 段会把
    model / context / permissions / mcp / skills / prompts 全部写丢。

全部在临时目录里 monkeypatch 路径，绝不读写真实的 ~/.dsone/config.json
或仓库根的 config.json；结束时恢复并 reload 一次。
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config as C  # noqa: E402
from app.tools import describe_shell_env  # noqa: E402
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = ROOT / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def write_json(path: str, obj) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def read_json(path: str):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


BASE = {
    "model": {"model_id": "proj-model", "api_base": "http://127.0.0.1:5757/v1"},
    "context": {"strategy": "truncate", "truncate": {"max_history_turns": 7}},
    "cache_profile": {"backend": "kvmem"},
    "tools": {
        "run_tasks": {"enabled": True, "max_tasks": 6},
        "code": {"enabled": True, "runtimes": [
            {"id": "py", "label": "PY", "exe": "", "ext": ".py"}]},
    },
    "permissions": {"defaultMode": "acceptEdits",
                    "additionalDirectories": ["D:/tmp"]},
    "mcp": {"enabled": False, "mcpServers": {}},
    "skills": {"enabled": True, "max_content_chars": 12345},
    "prompts": {"system_prompt": "PROJ-SYSTEM"},
}


def main() -> None:
    orig_user = C.USER_CONFIG_JSON_PATH
    orig_project = C.CONFIG_JSON_PATH
    with tempfile.TemporaryDirectory(prefix="dsone-cfg-") as td:
        project_cfg = os.path.join(td, "project", "config.json")
        user_cfg = os.path.join(td, "home", ".dsone", "config.json")
        C.CONFIG_JSON_PATH = project_cfg
        C.USER_CONFIG_JSON_PATH = user_cfg
        try:
            run_all(project_cfg, user_cfg)
        finally:
            C.USER_CONFIG_JSON_PATH = orig_user
            C.CONFIG_JSON_PATH = orig_project
            C.reload_config()
    print(f"[config_path] PASS={PASS} FAIL={FAIL}")
    sys.exit(1 if FAIL else 0)


def run_all(project_cfg: str, user_cfg: str) -> None:
    # ---------- 1) 用户级配置不存在：整份回落项目根 ----------
    write_json(project_cfg, BASE)
    C.reload_config()
    check("1.1 来源 = project", C.config_source() == "project", C.config_source())
    check("1.2 生效路径 = 项目根", C.active_config_path() == project_cfg)
    check("1.3 项目根 model 生效", C.DEFAULT_CONFIG["model_id"] == "proj-model",
          str(C.DEFAULT_CONFIG.get("model_id")))
    check("1.4 项目根 tools 生效", C.TOOLS_CONFIG["run_tasks"]["max_tasks"] == 6)
    check("1.5 项目根 prompts 生效",
          C.get_prompts_config()["system_prompt"] == "PROJ-SYSTEM")
    check("1.6 项目根 context / permissions 生效",
          C.CONTEXT_CONFIG["strategy"] == "truncate"
          and C.get_permissions_config()["additionalDirectories"] == ["D:/tmp"])
    check("1.7 无加载异常", C.config_status()["load_error"] == "")
    check("1.8 status 带四个诊断字段",
          all(k in C.config_status() for k in
              ("config_path", "config_source", "user_config_path",
               "project_config_path", "load_error")))

    # ---------- 2) 首次保存：完整基底 + 本次改动 ----------
    before = read_bytes(project_cfg)
    ok, err = C.save_tools_config({"run_tasks": {"max_tasks": 3}})
    check("2.1 首次保存成功", ok, err)
    check("2.2 用户级配置已创建", os.path.isfile(user_cfg))
    u = read_json(user_cfg)
    for key in ("model", "context", "cache_profile", "permissions",
                "mcp", "skills", "prompts"):
        check(f"2.3 基底保留 {key}", u.get(key) == BASE[key], f"{key}={u.get(key)}")
    check("2.4 本次改动写入", u["tools"]["run_tasks"]["max_tasks"] == 3)
    check("2.5 同段其它工具未丢",
          u["tools"]["code"] == BASE["tools"]["code"])
    check("2.6 项目根文件一字未改", read_bytes(project_cfg) == before)
    check("2.7 来源切换为 user", C.config_source() == "user")
    check("2.8 生效路径切换", C.active_config_path() == user_cfg)
    check("2.9 保存后热重载生效", C.TOOLS_CONFIG["run_tasks"]["max_tasks"] == 3)
    check("2.10 热重载后基底段仍在",
          C.DEFAULT_CONFIG["model_id"] == "proj-model"
          and C.get_prompts_config()["system_prompt"] == "PROJ-SYSTEM"
          and C.get_skills_config()["max_content_chars"] == 12345)

    # ---------- 3) 其它面板保存同样只写用户级配置 ----------
    ok2, err2 = C.save_prompts_config({"system_prompt": "USER-SYSTEM"})
    check("3.1 提示词保存成功", ok2, err2)
    ok3, err3 = C.save_permissions_config({"filesystem": {"readRoots": ["D:/r"]}})
    check("3.2 权限保存成功", ok3, err3)
    ok4, err4 = C.save_skills_config({"max_content_chars": 20000})
    check("3.3 Skills 保存成功", ok4, err4)
    u2 = read_json(user_cfg)
    check("3.4 三处改动都在用户配置",
          u2["prompts"]["system_prompt"] == "USER-SYSTEM"
          and u2["permissions"]["filesystem"]["readRoots"] == ["D:/r"]
          and u2["skills"]["max_content_chars"] == 20000)
    check("3.5 首次 tools 改动没被覆盖", u2["tools"]["run_tasks"]["max_tasks"] == 3)
    check("3.6 项目根仍一字未改", read_bytes(project_cfg) == before)

    # ---------- 4) 注入模型的配置路径必须跟着生效层切换 ----------
    rts = BASE["tools"]["code"]["runtimes"]
    text_user = describe_shell_env(config_path=C.active_config_path(), runtimes=rts)
    check("4.1 L0 给的是用户级路径",
          user_cfg.replace("\\", "/") in text_user, text_user)
    check("4.2 L0 不再给项目根旧路径",
          project_cfg.replace("\\", "/") not in text_user)

    # ---------- 5) 用户级配置损坏：回落项目根 + 诊断，且拒绝覆盖 ----------
    with open(user_cfg, "w", encoding="utf-8") as f:
        f.write("{ this is not json")
    C.reload_config()
    check("5.1 load_error 有诊断", bool(C.config_status()["load_error"]),
          C.config_status()["load_error"])
    check("5.2 明确说明已回落", "回落" in C.config_status()["load_error"])
    check("5.3 配置回到项目根基底",
          C.TOOLS_CONFIG["run_tasks"]["max_tasks"] == 6
          and C.DEFAULT_CONFIG["model_id"] == "proj-model")
    ok5, _ = C.save_tools_config({"run_tasks": {"max_tasks": 4}})
    check("5.4 坏文件不允许被保存覆盖", not ok5)

    # ---------- 6) 删掉用户级配置：干净回落（回退办法） ----------
    os.remove(user_cfg)
    C.reload_config()
    check("6.1 来源回到 project", C.config_source() == "project")
    check("6.2 诊断已清空", C.config_status()["load_error"] == "")
    check("6.3 项目根值恢复", C.TOOLS_CONFIG["run_tasks"]["max_tasks"] == 6)

    # ---------- 7) 两份都不存在：代码默认兜底 + 自动建数据目录 ----------
    os.remove(project_cfg)
    shutil.rmtree(os.path.dirname(user_cfg), ignore_errors=True)
    C.reload_config()
    check("7.1 代码默认 model 兜底",
          C.DEFAULT_CONFIG["model_id"] == C._DEFAULT_MODEL["model_id"])
    check("7.2 缺省来源仍是 project", C.config_source() == "project")
    ok6, err6 = C.save_tools_config({"run_tasks": {"max_tasks": 2}})
    check("7.3 无基底时也能保存", ok6, err6)
    check("7.4 数据目录被自动创建", os.path.isfile(user_cfg))
    u3 = read_json(user_cfg)
    check("7.5 空基底只写提交的段", list(u3.keys()) == ["tools"], str(list(u3.keys())))
    check("7.6 提交值生效", C.TOOLS_CONFIG["run_tasks"]["max_tasks"] == 2)
    check("7.7 缺省段走代码默认",
          C.DEFAULT_CONFIG["model_id"] == C._DEFAULT_MODEL["model_id"]
          and C.get_prompts_config()["system_prompt"] == C._DEFAULT_PROMPTS["system_prompt"])

    # ---------- 8) 静态断言：接线不能悄悄回退 ----------
    srv = server_code()
    check("8.1 L0 不再写死项目根路径", "config_path=CONFIG_JSON_PATH" not in srv)
    check("8.2 L0 用 active_config_path()", srv.count("active_config_path()") >= 2)
    check("8.3 /api/config 回显来源", "**config_status()" in srv)
    check("8.4 存在免重启重载接口", "/api/config/reload" in srv)
    check("8.5 前端有刷新按钮", 'id="toolsRefresh"' in src("static/index.html"))
    check("8.6 刷新会调重载接口", "/api/config/reload" in _read_app_js())
    check("8.7 面板显示配置来源", "renderToolsConfigSource" in _read_app_js())
    cfg_src = src("app/config.py")
    check("8.8 写入恒为用户级路径", "_write_config_json" in cfg_src
          and "path = USER_CONFIG_JSON_PATH" in cfg_src)
    check("8.9 项目根只在基底里被读", "else CONFIG_JSON_PATH" in cfg_src)


if __name__ == "__main__":
    main()
