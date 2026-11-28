# dsone 自测组织说明

`tests/` 是**调度与索引层**，不是脚本仓库：脚本本体仍在 `scripts/` 下，这里只放分组清单、统一 runner 和使用说明。

| 文件 | 作用 |
| --- | --- |
| `groups.json` | 77 个脚本的分组、解释器（`python` / `node`）与运行条件标注 |
| `run.py` | 分组串行 runner，`--list` 查看清单、`--dry-run` 预演命令 |
| `README.md` | 本页 |

## 分组

| 组 | 数量 | 默认跑 | 说明 |
| --- | --- | --- | --- |
| `unit` | 37 | 是 | 纯单元 / 桩断言为主，不默认要求外部服务与模型 |
| `ui` | 19 | 否 | 前端纯函数 + 浏览器 CDP 冒烟 |
| `e2e` | 13 | 否 | 需服务 + 本地模型，个别会写配置或起浏览器 |
| `demos` | 6 | 否 | 命令行示例与探针，人工运行为主 |
| `tools` | 2 | 否 | 基准测试与一次性修复脚本，非断言测试 |

`needs` 字段（`service` / `model` / `browser` / `config-write` / `network`）是全文关键词的**启发式标注**，只用于 `--list` 提示，runner 不会据此自动跳过任何脚本。

## 常用命令

```bash
python tests/run.py                        # 默认 unit 组
python tests/run.py --list                 # 列出全部分组与条件
python tests/run.py unit ui --only voice   # 按组 + 文件名子串筛选
python tests/run.py e2e --timeout 600      # 端到端（需服务 + 模型）
python tests/run.py all --dry-run          # 预演全部命令，不执行
python tests/run.py unit --fail-fast       # 首个失败即停止

python dsone_ctl.py selftest               # 等价于 python tests/run.py
python dsone_ctl.py selftest ui --only voice
python dsone_ctl.py selftest --list
```

`dsone_ctl.py selftest` 后的参数原样透传给 `tests/run.py`；解释器取 `DSONE_TEST_PYTHON`（未设则取 `DSONE_PYTHON`，再回落到调用 `dsone_ctl.py` 的解释器）。自测建议显式用 `D:\soft\miniconda\envs\myenv\python.exe`。

## 静态接线断言

结构改造后实现分散在 `app/api/`、`app/shell_env.py`、`docs/` 等位置，
直接读单个文件会误报。脚本统一从 `scripts/server_sources.py` 取聚合视图：
`server_code()` / `server_ast()`（server.py + api/*.py）、`tools_code()`、
`docs_code()`、`read(rel)`。详见 [08 自测](../docs/08-testing.md)。
新增路由文件会被自动纳入，不要在脚本里再写死 `app/server.py` 单文件路径。

## 约束与已知坑

- **串行执行**：`test_config_path.py` 等脚本会写 `config.json`，并行会互相污染，runner 不提供并行选项。
- **配置隔离**：会写用户级配置的脚本，先设 `DSONE_USER_CONFIG_PATH` 指向临时文件；CDP 冒烟会污染真实工作空间，跑完要还原快照。
- **cwd 固定为项目根**：部分脚本用了 `sys.path.insert(0, ".")`，从别处直接调用可能失败，走 runner 即可。
- **e2e / ui 需人工备好环境**：服务、llama-server（5757）、8099 临时实例、Edge headless；runner 只做调度，不负责拉起。
- **失败输出**：默认只打印失败脚本的最后 30 行，加 `--verbose` 可看全部。
- **桩写法**：`_stream_model_call` 的测试桩统一用 `**_kw` 吸收 `reasoning_budget` 等新增采样参数。2026-11-28 已批量修复 7 处旧签名（`test_stall_detection` / `test_agent_continue` / `test_final_round` / `test_rt_summary` / `test_e2e_file_diff`）；`test_steering.py` 原本已显式支持。
- **已修复（生产代码 bug）**：`run_tasks` 子任务曾全部无内容——`app/agent_loop.py` 的 `run_subtasks` 签名漏了 `reasoning_budget`，内部引用未定义变量抛 `NameError` 被兜底 except 吞掉。已补签名 + 父循环透传（共 2 行），并给 `test_rt_summary.py` 加签名 / AST 防复发断言；该脚本现已全绿。改服务代码后需 `python dsone_ctl.py restart` 才生效。
- **已知失败**：`test_e2e_file_diff.py` 的 3 项 permissions 失败、`demo_tools.py` 的断言漂移属已知，不计入回归结论。
- **2026-11-28 基线**：10 个纯桩 / 纯函数脚本串行回归 10 PASS / 0 FAIL；生产代码仅 `app/agent_loop.py` 2 行参数传递，不涉及提示词、工具 schema / 顺序与 L0 文本，KV 前缀不受影响。

## 为什么没有物理分层到 `tests/unit/` 等目录

现有 77 个脚本里有 4 个硬编码 `F:/project/dsone`、4 个依赖 cwd、19 个 JS 用 `__dirname/..` 拼 `static/` 与项目根，还有脚本用 `os.path.dirname(__file__)/..` 落临时工作空间、写 bench 报告到自身目录、通过子进程拼路径。整体搬迁会同时打散这些假设，并且 README 里 35 处 `scripts/xxx` 命令会全部失效。

因此本轮先做**逻辑分层 + 统一入口 + 兼容保留**：分组、批量执行、条件标注、单一入口的收益已拿到，脚本本体与历史命令零改动。物理搬迁留作单独一轮，前置条件是统一路径 bootstrap + 旧路径薄包装 + 全量回归。

## 新增脚本规范

新脚本仍放 `scripts/`，并在 `tests/groups.json` 里登记分组。定位项目根一律用 `Path(__file__).resolve().parents[1]`（`scripts/xxx.py` 的父目录的父目录即项目根），不要硬编码绝对路径，也不要依赖当前工作目录；需要写配置的用 `DSONE_USER_CONFIG_PATH` 指到临时文件。
