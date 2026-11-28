# 08 自测

> 返回 [README](../README.md) · 维护者说明见 [tests/README.md](../tests/README.md)

`tests/` 是**调度与索引层**：77 个脚本本体仍在 `scripts/`，`tests/groups.json` 负责分组，`tests/run.py` 负责串行执行，`dsone_ctl.py selftest` 是统一入口。

## 分组

| 组 | 数量 | 默认 | 内容 |
| --- | --- | --- | --- |
| `unit` | 37 | 是 | 纯单元 / 桩断言为主，不默认要求外部服务与模型 |
| `ui` | 19 | 否 | 前端纯函数 + 浏览器 CDP 冒烟 |
| `e2e` | 13 | 否 | 需服务 + 本地模型，个别会写配置或起浏览器 |
| `demos` | 6 | 否 | 命令行示例与探针 |
| `tools` | 2 | 否 | 基准测试与一次性修复脚本 |

`--list` 会显示每个脚本的解释器与 `needs` 标注（`service` / `model` / `browser` / `config-write` / `network`）。这些是全文关键词的启发式提示，**不会**自动跳过脚本。

## 命令

```bash
python dsone_ctl.py selftest                       # 默认 unit 组
python dsone_ctl.py selftest --list                # 全部分组清单
python dsone_ctl.py selftest unit ui --only voice  # 组 + 文件名子串
python dsone_ctl.py selftest all --dry-run         # 预演全部命令
python dsone_ctl.py selftest unit --fail-fast      # 首个失败即停止
python dsone_ctl.py selftest e2e --timeout 600
```

也可直接 `python tests/run.py ...`（参数完全一致）。`selftest` 的解释器优先级：`DSONE_TEST_PYTHON` → `DSONE_PYTHON` → 调用 `dsone_ctl.py` 的解释器；日常自测用 `D:\soft\miniconda\envs\myenv\python.exe`。

## 静态接线断言的聚合源码视图

不少自测用「源码里必须有某个字符串 / 某个类是模块级 helper」来守住接线。
2026-11-28 的结构改造把实现分散到了多个文件，只读单文件会误报接线丢失，
所以统一走 [`scripts/server_sources.py`](../scripts/server_sources.py)：

| 助手 | 覆盖范围 |
| --- | --- |
| `server_code()` | `app/server.py` + `app/api/*.py` 源码文本 |
| `server_ast()` | 逐文件 parse 后合并的 AST，用于 `Handler` 类结构 / 模块级 helper 断言 |
| `tools_code()` | `app/tools.py` + `app/shell_env.py` |
| `docs_code()` | `README.md` + `docs/*.md`（原 1650 行 README 的分册） |
| `read(rel)` | 上面三类路径自动返回聚合视图，其它路径照旧读单文件 |

断言检查的是「接线是否存在」而不是「住在哪个文件」，聚合后护栏不削弱、
覆盖反而更全。新增 `app/api/routes_*.py` 会被 `glob` 自动纳入，无需逐个改测试。
注意 `server_ast()` 是逐文件 parse 再合并，避免聚合文本里多条
`from __future__ import annotations` 影响 `ast.parse`。

## 已知坑

- **一律串行**：`test_config_path.py` 等会写 `config.json`，并行会互相污染；runner 不提供并行选项。
- **配置 / 工作空间隔离**：写用户级配置的脚本先设 `DSONE_USER_CONFIG_PATH` 指向临时文件；CDP 冒烟会污染真实工作空间，跑完需还原快照。
- **cwd 固定项目根**：部分脚本用 `sys.path.insert(0, ".")`，从别处直接调用可能失败，走 runner 即可。
- **e2e / ui 需人工备环境**：服务、llama-server（5757）、8099 临时实例、Edge headless；runner 只调度，不负责拉起。
- **失败输出**：默认只打印失败脚本最后 30 行，`--verbose` 打印全部。
- **桩写法**：`_stream_model_call` 的测试桩一律用 `**_kw` 吸收 `reasoning_budget` 等新增采样参数；2026-11-28 已批量修复 7 处旧签名，避免契约演进让整个 unit 组误报崩溃。
- **已修复**：`run_tasks` 子任务曾全部返回空——`run_subtasks` 漏声明 `reasoning_budget`，`NameError` 被兜底 except 吞掉。已在 `app/agent_loop.py` 补参数链并加防复发断言，`test_rt_summary.py` 全绿；服务需重启后生效。
- `test_e2e_file_diff.py` 的 3 项 permissions 失败、`demo_tools.py` 的断言漂移属已知，不计入回归结论。
- **当前基线（2026-11-28 结构改造 B1–B3 + 历史失败收尾后）**：全量 unit 37 个，**36 PASS / 1 FAIL**。唯一失败是 `test_prompt_no_split.py`，需带 token 的真实服务（当前 401），属环境性失败，与代码改动无关。
- **历史基线沿革**：改造前 27 PASS / 10 FAIL → B1–B3 后 32 PASS / 5 FAIL（顺带修好文档拆分失配与过期工具顺序断言 5 项，未引入新增失败）→ 收尾后 36 PASS / 1 FAIL。收尾修的 4 项均为历史遗留的测试过期：`test_reasoning_rounds.py`（前端 `updateReasoningBoxIn` 加了 `plan` 参数，字符串断言同步）、`test_run_tasks_advanced.py` / `test_run_tasks_stub.py`（所有模型桩统一补 `**_kw` 吸收 `reasoning_budget`）、`test_bash_sandbox.py`（`inherit` 已改为返回全量环境副本 + 强制 UTF-8，断言与 `build_child_env` docstring 同步）。另外用 `CHAT_PORT=8099` 起临时实例做过真实 HTTP 冒烟（`/api/health`、静态页、`/api/config`、`/api/skills` 等均 200），确认拆分后路由在真实服务里可用。

## 历史命令仍然可用

`python scripts/test_context_pipeline.py`、`node scripts/test_ui_voice.js` 等原命令未改动；README 各分册里保留的 `scripts/xxx` 命令也继续有效。

没有把脚本物理搬到 `tests/unit/` 等目录，是因为现有脚本存在硬编码绝对路径、cwd 依赖、`__dirname/..` 定位 `static/`、临时工作空间与 bench 报告落在自身目录等假设，整体搬迁会同时打散它们。物理分层留作单独一轮：先统一路径 bootstrap、再给旧路径留薄包装、最后全量回归。新增脚本的规范见 [tests/README.md](../tests/README.md)。
