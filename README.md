# dsone

本地个人 AI 助手：自研 HTTP 服务 + 工具调用 Agent 循环 + 自包含 Web 前端。
后端仅依赖 Python 标准库与 smolagents，前端无 CDN、无构建；默认对接本机 llama-server（OpenAI 兼容接口，`http://127.0.0.1:5757/v1`）。

## 特性

- **Agent 循环与工具调用**：bash / code / run_tasks / orchestrate / websearch / webfetch / 定时任务 / 长期记忆 / Skills / MCP 外部工具，统一在受控工具集内执行。
- **多智能体**：`run_tasks` 一次性并行拆分、`orchestrate` 模型自主编排（supervisor-worker + 共享黑板）、swarm 多智能体协同群聊（全局智能体注册、协调者循环、群级文件隔离，独立页面 `/swarm.html`）。
- **上下文管线**：分层压缩、工具结果跨轮历史、摘要冻结、前缀缓存友好的 CacheProfile、运行中插话（Steering）。
- **长期记忆**：Markdown 主题笔记 + 本地 ONNX 向量检索（bge-small-zh，CPU），三层检索（召回 → 精排 → 关联扩展），每轮预检索注入，后台固化 daemon。
- **工作空间与归档**：会话按时间归档，跨会话工作区，历史全文可检索。
- **语音**：本地 ASR 输入 + 可配 TTS 朗读。
- **自测体系**：`dsone_ctl.py selftest` 统一入口，unit / e2e 分组，静态接线断言。

## 环境要求

- Python ≥ 3.10（Windows / Linux 均可）
- 本机运行一个 OpenAI 兼容推理服务（默认 `http://127.0.0.1:5757/v1`，如 llama.cpp 的 llama-server）
- 可选：`onnxruntime` 装不上时向量记忆检索自动降级，不影响其余功能

## 快速开始

```bash
pip install -r requirements.txt
cp config.example.json config.json        # 或直接使用用户级 ~/.dsone/config.json（优先于项目配置）
python main.py                            # 监听 http://127.0.0.1:4466
```

> 服务端口默认 `4466`，可用环境变量 `CHAT_PORT` 覆盖（见 `app/config.py`）；模型服务地址在 `config.json` 的 `model.api_base` 配置。

配置要点见 `config.example.json`：模型接入（`model.*`）、上下文压缩（`context.*`）、工具开关与安全策略（`tools.*`）等。配置修改后不会自动热生效：需重启服务，或调用 `POST /api/config/reload` 从磁盘重新加载（免重启热生效）。

## 验证服务已就绪

```bash
python dsone_ctl.py status                 # 确认实例在监听
```

浏览器打开 `http://127.0.0.1:4466` 即可使用 Web 前端（多智能体协同群聊在 `/swarm.html`）。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `python main.py` | 唯一启动入口 |
| `python dsone_ctl.py status` | 查看实例 / 锁 / 监听进程 |
| `python dsone_ctl.py restart` | **重启唯一入口**（见下方约定） |
| `python dsone_ctl.py logs` | 查看服务日志 |
| `python dsone_ctl.py selftest --list` | 自测分组清单与运行条件 |
| `python dsone_ctl.py selftest` | 默认跑 unit 组 |
| `python dsone_ctl.py selftest e2e --timeout 600` | 端到端（需服务 + 模型在线） |

## 项目结构

```
dsone/
├── main.py               # 唯一启动入口
├── dsone_ctl.py          # 唯一控制入口：restart / status / logs / selftest
├── app/                  # 后端包
│   ├── server.py         # HTTP 服务与路由装配
│   ├── api/              # 在途回合 turn.py + 按域路由 routes_*.py
│   ├── agent_loop.py     # Agent 主循环（线性状态机）
│   ├── tools.py          # 工具注册与执行
│   ├── swarm.py          # 多智能体协同群聊
│   ├── memory*.py        # 长期记忆：检索 / 预检索 / 固化 / 聚类树
│   ├── embedding.py      # 本地 ONNX 向量模型（512 维，CPU）
│   └── ...
├── static/               # 自包含前端（无 CDN、无构建；含 swarm.html 协同作战室）
├── scripts/              # 自测 / 示例 / 探针 / 基准脚本
├── tests/                # 测试分组清单 + 统一 runner
├── docs/                 # 分主题详细文档
├── config.example.json   # 配置模板
└── requirements.txt      # 钉死版本的依赖清单
```

## 文档

| 文档 | 内容 |
| --- | --- |
| [01 快速上手与项目结构](docs/01-getting-started.md) | 完整目录树、安装启动、命令行示例、前端布局、治理约定 |
| [02 工作空间与系统配置](docs/02-workspace-config.md) | 工作空间 / 会话目录、`config.json` 全字段 |
| [03 上下文管线与缓存](docs/03-context.md) | 分层压缩、工具结果历史、CacheProfile、Steering、逐条归档 |
| [04 Agent 与工具](docs/04-agent-tools.md) | 任务拆分、run_tasks、orchestrate、swarm 协同群聊、内置工具、文件权限 |
| [05 MCP、Skills 与日志面板](docs/05-integrations.md) | 外部工具接入、技能按需加载、对话日志面板 |
| [06 长期记忆与会话归档](docs/06-memory.md) | 向量库、三层检索、经验卡、记忆固化、归档与历史检索 |
| [07 API 与语音](docs/07-api-voice.md) | API 一览（含 `/api/swarm/*`）、本地 ASR / TTS |
| [08 自测](docs/08-testing.md) | 分组、统一入口、运行条件与已知坑 |

## 开发约定

- **重启只用 `python dsone_ctl.py restart`**。Windows 上 `SO_REUSEADDR` 允许多个 `main.py` 同时监听同一端口，请求会随机落到旧实例；`dsone_ctl.py` 经 `app/restart_coordinator.py` 用单实例锁与 `instance_id` 保证重启真正生效。不要即兴 `nohup main.py` 或 `taskkill /T`。
- **依赖版本钉死在 `requirements.txt`**：`smolagents==1.26.0` 手工适配过 `ChatMessage` 形态，升级会改变缓存计算身份（前缀逐 token 失效），升级前必须跑回归自测。已验证组合为 `smolagents==1.26.0` + `openai==3.37.0`（成对验证），二者需一并升降。
- **配置优先级**：用户级 `~/.dsone/config.json` > 项目根 `config.json`，同一时刻只有一份整份生效。
- **改 `server.py` 后**跑 `scripts/test_context_events.py`（类结构与接线 AST 断言）；会写配置的测试不要并行。

## 常见问题

- **改了配置不生效？** 配置不自动热加载，重启或 `POST /api/config/reload`（见上文配置说明）。
- **Windows 上重启后行为异常？** 不要手工杀进程再启动，统一用 `python dsone_ctl.py restart`（原因见「开发约定」）。
- **向量记忆检索报错？** `onnxruntime` 装不上时向量检索自动降级，其余功能不受影响（见「环境要求」）。

## License

个人项目，暂未开源授权。
