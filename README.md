# dsone

本地大模型 Agent 对话项目：后端仅用 Python 标准库 + smolagents，前端为自包含页面（无 CDN 依赖）。
默认对接本机 llama-server（OpenAI 兼容接口，`http://127.0.0.1:5757/v1`）。

> 本页是**索引 + 快速上手**。原 1650 行 README 已按主题拆到 [`docs/`](docs/)，章节内容、代码块与命令全部原样保留，未做改写。

## 快速上手

```bash
pip install -r requirements.txt
cp config.example.json config.json        # 或直接用用户级 ~/.dsone/config.json（优先）
python main.py                           # http://127.0.0.1:4466
python dsone_ctl.py status               # 查看实例 / 锁 / 监听进程
python dsone_ctl.py restart              # 重启唯一入口
python dsone_ctl.py selftest             # 自测统一入口（默认 unit 组）
```

**重启唯一入口**：桌面、agent、手工都只用 `python dsone_ctl.py restart`，不要即兴 `nohup main.py` / `taskkill /T`。Windows 上 `SO_REUSEADDR` 允许多个 `main.py` 同时监听同一端口，请求会随机落到旧实例；现在由 `app/restart_coordinator.py` 用单实例锁与 `instance_id` 保证 `pid` 和 `instance_id` 都变才算重启成功。详见 [01 快速上手与项目结构](docs/01-getting-started.md)。

**上帝文件治理（2026-11-28 已落地 B1–B3）**：`server.py` 从 3950 行降到 1010 行——在途回合抽到 `app/api/turn.py`（B1），61 个路由方法体按域拆到 `app/api/routes_*.py`（B2），`Handler` 只保留同名薄委托（类方法数 / 签名 / 装饰器不变）；`tools.py` 从 3469 行降到 2476 行——平台探测与命令安全抽到 `app/shell_env.py`（B3），62 个名字 re-export 保持兼容。前端 `app.js`（9378 行）已于 2026-12-29 按职责拆为 `static/app-core/mcp/chat/tools/workspace/tasks/voice.js` 7 个经典脚本（无构建、按序加载，`index.html` 接线）；仍是单文件大模块的只有 `agent_loop.py`(2499 行)——线性状态机，评估后不拆。静态接线断言统一走 [`scripts/server_sources.py`](scripts/server_sources.py) 的聚合源码视图。

**记忆检索三层重构（2026-12-30）**：`_memory_search_hits` 从旧版 6 层（树路由→索引→子串→向量→重排→兜底）压缩为 3 层——① 召回（L1 索引路由 ∪ 向量语义检索，并行取并集）→ ② 精排（统一分数闸门 `score ≥ max(0.35, top×0.6)`）→ ③ 关联扩展（`_memory_link_expand`，命中行向量反查库补关联行，只增不删）。砍掉 L0 树路由（半残）、L2 子串路（命中率极低），L4 分词兜底升格为通用精排。新增经验卡系统（`~/.dsone/memory/experience.md`，`[经验 日期]` 格式 + tags + 关联词）。详见 [06 长期记忆](docs/06-memory.md)。

**多智能体协同群聊（swarm，2026-12-31）**：在 `orchestrate`（模型自主发起的一次性编排）之外，新增用户主动发起、可长期存在的多智能体协同。智能体是**全局注册的一等实体**（手动编排身份 / 人设 / 模型，可被多群复用），每群一个协调者循环「读群聊 + 黑板 → 派活 / 插话 / 收尾」，成员用真实工具集执行、结果写回共享黑板（复用 `Blackboard`，成果沉淀不重复计算）。聊天群形式展现（波次分组 + @提及 + 成员状态点），支持运行中插话（下一轮自动生效）与群级文件隔离。独立页面 `/swarm.html`（协同作战室），顶栏「🐝 协同群」进入。详见 [04 Agent 与工具](docs/04-agent-tools.md) 的 swarm 章节与 [07 API](docs/07-api-voice.md) 的 `/api/swarm/*`。

## 项目结构速览

```
dsone/
├── main.py               # 唯一启动入口
├── dsone_ctl.py          # 唯一控制入口：restart / status / logs / start / selftest
├── app/                  # 后端包
│   ├── api/              # 在途回合 turn.py + 按域路由 routes_*.py
│   ├── shell_env.py      # 平台 / Shell 探测与命令安全
│   ├── embedding.py      # bge-small-zh ONNX 向量模型（512 维，CPU）
│   ├── vectorstore.py    # SQLite 向量库（sidecar 索引，可删可回填）
│   ├── memory_prefetch.py# 每轮预检索注入（指纹去重、缓存纪律）
│   ├── memory_tree.py    # 软聚类树（派生视图，检索链路已不依赖）
│   ├── memory_consolidate.py # 记忆固化（后台 daemon，6h 巡检）
│   ├── swarm.py          # 多智能体协同群聊（智能体注册表 + 群 + 协调者循环）
│   └── ...               # server.py / tools.py / agent_loop.py 等
├── static/               # 自包含前端（无 CDN、无构建；含 swarm.html 协同作战室）
├── scripts/              # 自测 / 示例 / 探针 / 基准脚本 + 静态断言聚合助手
├── tests/                # 测试分组清单 + 统一 runner（调度层）
├── docs/                 # 分主题文档
├── config.example.json   # 共享配置模板
└── requirements.txt
```

逐文件说明与完整目录树见 [01 快速上手与项目结构](docs/01-getting-started.md)。

## 文档索引

| 文档 | 内容 |
| --- | --- |
| [01 快速上手与项目结构](docs/01-getting-started.md) | 目录树、安装 / 启动、命令行示例、前端布局、重启与治理约定 |
| [02 工作空间与系统配置](docs/02-workspace-config.md) | 工作空间 / 会话三层目录、`config.json` 全字段 |
| [03 上下文管线与缓存](docs/03-context.md) | L0–L3 分层、工具结果跨轮历史、CacheProfile、命中统计、压缩提示条、Steering、逐条归档 |
| [04 Agent 与工具](docs/04-agent-tools.md) | 任务拆分、run_tasks、多 Agent 编排、多智能体协同群聊（swarm）、内置工具、文件权限、diff 卡片 |
| [05 MCP、Skills 与日志面板](docs/05-integrations.md) | 外部工具接入、技能按需加载、对话日志面板 |
| [06 长期记忆与会话归档](docs/06-memory.md) | 向量库、三层检索架构、关联扩展、经验卡、记忆预检索、回填对账、固化与聚类树、归档与历史检索 |
| [07 API 与语音](docs/07-api-voice.md) | API 一览（含 `/api/swarm/*` 协同群聊）、本地 ASR / TTS |
| [08 自测](docs/08-testing.md) | 分组、统一入口、运行条件与已知坑 |

### 原章节 → 新位置（保留旧锚点）

下表保留原 README 全部二级标题的锚点，旧链接 `README.md#xxx` 会落到这里，再点进对应分册。

| 原章节 | 所在文档 |
| --- | --- |
| <a id="项目结构"></a>项目结构 | [快速上手与项目结构](docs/01-getting-started.md) |
| <a id="安装"></a>安装 | [快速上手与项目结构](docs/01-getting-started.md) |
| <a id="启动-web-服务"></a>启动 Web 服务 | [快速上手与项目结构](docs/01-getting-started.md) |
| <a id="命令行示例可选"></a>命令行示例（可选） | [快速上手与项目结构](docs/01-getting-started.md) |
| <a id="前端布局会话--配置分离"></a>前端布局（会话 / 配置分离） | [快速上手与项目结构](docs/01-getting-started.md) |
| <a id="工作空间文件夹地址与会话时间命名的文件夹"></a>工作空间（文件夹地址）与会话（时间命名的文件夹） | [工作空间与系统配置](docs/02-workspace-config.md) |
| <a id="系统配置configjson"></a>系统配置（config.json） | [工作空间与系统配置](docs/02-workspace-config.md) |
| <a id="上下文分层管线拆给大模型"></a>上下文分层管线（拆给大模型） | [上下文管线与缓存](docs/03-context.md) |
| <a id="拆分成任务执行plan-and-execute"></a>拆分成任务执行（plan-and-execute） | [Agent 与工具](docs/04-agent-tools.md) |
| <a id="agent-自主拆分执行run_tasks"></a>Agent 自主拆分执行（run_tasks） | [Agent 与工具](docs/04-agent-tools.md) |
| <a id="多-agent-编排orchestrate"></a>多 Agent 编排（orchestrate） | [Agent 与工具](docs/04-agent-tools.md) |
| <a id="多智能体协同群聊swarm"></a>多智能体协同群聊（swarm） | [Agent 与工具](docs/04-agent-tools.md) |
| <a id="agent-工具bash--code--run_tasks--orchestrate--websearch--webfetch--search_history--schedule_task--memory--load_skill--mcp"></a>Agent 工具（bash / code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory / load_skill / MCP） | [Agent 与工具](docs/04-agent-tools.md) |
| <a id="mcp-服务器外部工具接入"></a>MCP 服务器（外部工具接入） | [MCP、Skills 与日志面板](docs/05-integrations.md) |
| <a id="skills按需加载的专业技能"></a>Skills（按需加载的专业技能） | [MCP、Skills 与日志面板](docs/05-integrations.md) |
| <a id="逐条上下文控制与归档"></a>逐条上下文控制与归档 | [上下文管线与缓存](docs/03-context.md) |
| <a id="长期记忆memorymarkdown-笔记--向量检索"></a>长期记忆（memory：Markdown 笔记 + 向量检索） | [长期记忆与会话归档](docs/06-memory.md) |
| <a id="会话归档与历史检索"></a>会话归档与历史检索 | [长期记忆与会话归档](docs/06-memory.md) |
| <a id="api-一览"></a>API 一览 | [API 与语音](docs/07-api-voice.md) |
| <a id="语音输入与朗读本地-asr--可配-tts"></a>语音输入与朗读（本地 ASR / 可配 TTS） | [API 与语音](docs/07-api-voice.md) |

## 自测

```bash
python dsone_ctl.py selftest --list                    # 分组清单与运行条件
python dsone_ctl.py selftest                          # 默认 unit 组（37 个）
python dsone_ctl.py selftest unit ui --only voice     # 按组 + 文件名子串
python dsone_ctl.py selftest e2e --timeout 600        # 端到端（需服务 + 模型）
```

等价于直接跑 `python tests/run.py ...`。脚本本体仍在 `scripts/`，`python scripts/test_x.py`、`node scripts/test_ui_x.js` 等历史命令**全部保持可用**；分组表、约束与暂不物理搬迁的原因见 [08 自测](docs/08-testing.md) 和 [tests/README.md](tests/README.md)。

## 约定

- 依赖版本见 `requirements.txt`：`smolagents==1.26.0` 手工适配过 `ChatMessage` 形态，升级会改变缓存计算身份（前缀逐 token 失效），升级前跑回归自测。
- 用户级 `~/.dsone/config.json` 优先于项目根配置，同一时刻只有一份整份生效；配置不热生效，需重启或 `/api/config/reload`。
- 改 `server.py` 后跑 `scripts/test_context_events.py`（类结构与接线 AST 断言）；会写配置的测试不要并行。
