# dsone

本地大模型 Agent 对话项目：后端仅用 Python 标准库 + smolagents，前端为自包含页面（无 CDN 依赖）。
默认对接本机 llama-server（OpenAI 兼容接口，`http://127.0.0.1:5757/v1`）。

## 项目结构

```
dsone/
├── main.py               # 唯一启动入口（python main.py）
├── config.json           # 项目根只读兜底 / 模板（首次保存前它是生效配置）
├── config.example.json   # 共享配置模板：字段同构、值中性，新机器复制成 config.json
├── app/                  # 后端包
│   ├── __init__.py
│   ├── config.py         # 端口 / 路径 / 模型默认配置（优先读 ~/.dsone/config.json）
│   ├── llm.py            # 模型封装（call_llm / stream_llm，reasoning 预算与半成品判定）
│   ├── workspace.py      # 工作空间 / 会话管理（创建 / 列表 / 上下文读写，三层目录）
│   ├── server.py         # HTTP 服务 + SSE 对话 + 各 API 路由
│   ├── prompt.py         # 系统提示词（全项目唯一事实来源）
│   ├── memory.py         # 对话记忆（上下文读写 / 裁剪）
│   ├── embedding.py      # 本地 ONNX embedding（bge-small-zh-v1.5 int8，纯 Python WordPiece，缺失自动下载 / 失败降级）
│   ├── vectorstore.py    # SQLite 向量库（记忆条目向量 + 余弦检索）
│   ├── backfill.py       # 记忆向量库对账（回填缺失 / 清孤儿，--dry-run）
│   ├── context_manager.py# 上下文管线（完整历史 → 压缩阈值冻结摘要分叉 → 窗口硬上限强制裁剪）
│   ├── tool_history.py   # 工具轨迹跨轮治理（落盘紧凑化 + 旧结果占位化，microcompact）
│   ├── cache_profile.py  # 后端缓存能力档案（只读探测 + 档案解析）
│   ├── tasks.py          # 任务分解（把复杂需求拆成子任务并依次执行）
│   ├── agent_loop.py     # Agent 工具调用循环（ReAct 式 function calling）
│   ├── event_bus.py      # 会话级 SSE 事件总线（job_done / chat_done 多设备广播，第二条推送通道）
│   ├── llm_log.py        # LLM 对话日志（内存环形缓冲，供前端日志面板，不持久化）
│   ├── notify.py         # 飞书推送（企业自建应用机器人，daemon 线程，未配置时整体静默）
│   ├── tools.py          # 工具注册表 + 启动期平台剖面 + 内置工具（run_bash / run_code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory）
│   ├── bash_process.py   # 进程生命周期（登记表 / Job Object / 进程树终止 / 后台守护），从 tools.py 抽出
│   ├── bash_sandbox.py   # bash 纵深防御（网络 / 环境变量 / 硬拒绝 / 审计 / 孤儿登记），纯函数无状态
│   ├── permissions.py    # Claude Code 风格文件权限（工作空间边界 / 读写分离 / 规则 / 审批）
│   ├── file_diff.py      # 文件改动红绿 diff（独立 SSE 旁路，不进上下文）
│   ├── stall.py          # 停滞检测（进展签名判定「卡住换方式」，与 max_rounds 保险丝分离）
│   ├── steering.py       # 回合内引导（agent 回合进行中向邮箱投递补充指令）
│   ├── scheduler.py      # 定时任务调度（cron / interval，到点向会话注入指令跑一轮 agent 回合）
│   ├── orchestrator.py   # 多 agent 编排（supervisor-worker + 持久黑板，多波次 / 改派 / 断点续跑）
│   ├── worker_msgs.py    # worker 间通信（send_message 直连邮箱 + 排队投递 + 黑板审计，编排专用）
│   ├── mcp.py            # MCP 客户端（stdio / http / sse，工具发现、调用、连接生命周期）
│   ├── mcp_config.py     # 市面通用 mcpServers JSON ↔ 内部 servers 列表互转（纯函数）
│   ├── skills.py         # Agent Skills（SKILL.md 解析 / 发现 / 安装 / 启停 / load_skill 工具）
│   └── voice.py          # 本地语音（SenseVoice ASR + Silero VAD 断句 + TTS：edge 在线优先 / Kokoro 本地兜底）
├── static/
│   ├── index.html        # 前端结构（左侧会话目录 + 右侧对话区 + 设置弹框 / 日志抽屉，无 CDN）
│   ├── styles.css        # 前端样式（同上，无 CDN）
│   ├── voice-worklet.js  # 麦克风直采 AudioWorklet（16kHz Int16 PCM，不占主线程、不丢帧）
│   └── app.js            # 前端逻辑（对话流、Markdown 渲染、会话树、设置弹框、上下文策略、工具调用卡片、日志面板、定时任务 / CLI 注册表面板）
├── scripts/
│   ├── demo_chat.py      # 可选：命令行直接调模型的示例
│   ├── test_context_pipeline.py      # 单元：分层管线 + 能力档案 + 冻结摘要（95 断言）
│   ├── test_e2e_context_pipeline.py  # 端到端：真实模型验证前缀命中与 L3（需服务 + 模型）
│   ├── demo_tasks.py     # 可选：演示任务分解规划（无需真实模型）
│   ├── demo_tools.py     # 可选：演示 bash 工具 + Agent 循环（无需真实模型）
│   ├── smoke_e2e.py      # 可选：端到端冒烟（需 llama-server + 本服务在跑）
│   ├── test_projects_api.py   # 单元：项目 / 会话 CRUD + 上下文兼容 + 提示词注入
│   ├── test_ui_workspace.js   # 浏览器端到端：项目 + 会话侧栏（Edge + CDP，需本服务在跑）
│   ├── test_orchestrate.py    # 单元：编排 14 节桩（跨进程锁 + 通信全链路，无需真实模型）
│   ├── test_worker_sender.py  # 单元：send_message / bb_write 接线打桩集成
│   ├── test_e2e_orchestrate.py  # 端到端：真模型编排主流程（需服务 + 模型）
│   ├── test_e2e_worker_comms.py # 端到端：worker 互发 / 直投 / 延迟投递 / 留痕（需服务 + 模型）
│   ├── test_restart_ctl.py    # 单元：重启仲裁（孤立端口 + 假 health，不碰真实服务）
│   ├── test_ui_orchestrate.js # 浏览器端到端：黑板面板 / 详情弹层 / 刷新回放 / 窄屏（Edge + CDP）
│   ├── test_voice.py          # 单元：语音断句 / 清洗 / ASR 回环 / 流式 TTS（有模型时跑真实识别合成）
│   └── test_ui_voice.js       # 单元：语音前端纯函数 + 接线断言（Node，无需服务）
├── dsone_ctl.py          # 唯一控制入口：restart / status / logs / start（桌面与 agent 都用它）
├── restart_watchdog.py   # 重启看门狗：等端口+旧PID释放 → 拉起新实例 → 核验 pid+instance_id
├── app/restart_coordinator.py  # 单实例锁 / 重启幂等锁 / instance_id / 阶段状态文件
└── requirements.txt
```

> **重启唯一入口（2026-11-28）**：桌面 `dsone-快速重启.bat`、agent、手工操作都只用
> `python dsone_ctl.py restart`（另有 `status` / `logs` / `start`）。不要再即兴
> `nohup main.py` / `taskkill /T` / 一次性 ps1。原因：Windows 上 `SO_REUSEADDR`
> 允许多个 `main.py` 同时 LISTEN 4466，请求会随机落到旧实例（改完代码像没生效）。
> 现在 `app/restart_coordinator.py` 用单实例锁拒绝重复启动，重启锁保证同一时刻只有
> 一个 watchdog；`/api/health` 返回 `instance_id`，**pid 和 instance_id 都变**才算
> 重启成功。排查用 `dsone_ctl.py status`（会列出所有监听进程），阶段状态在
> `logs/restart_state_4466.json`，新实例日志在 `logs/instances/`。

> **上帝文件治理（2026-11-15）**：`server.py` / `tools.py` / `agent_loop.py` 仍是
> 单文件大模块。本轮把 `tools.py` 里内聚的「进程登记 + Windows Job Object + 进程树
> 终止 + 后台守护」整段（436 行）抽到 `app/bash_process.py`，并把新增的边界安全逻辑
> 放进 `app/bash_sandbox.py`；`tools.py` 通过同名别名保持全部旧调用点兼容，
> 老会话回放与自测脚本无需改动。`server.py` 的路由拆成 `app/api/` 属于更大的
> 结构性重构，需单开一轮（本轮安全改动不与大搬迁混在一起）。

## 安装

```bash
pip install -r requirements.txt
```

## 启动 Web 服务

在 `dsone/` 目录下运行（唯一入口）：

```bash
python main.py
```

打开 `http://127.0.0.1:4466` 即可对话。端口可用环境变量 `CHAT_PORT` 覆盖。

## 命令行示例（可选）

```bash
python scripts/demo_chat.py
```

## 前端布局（会话 / 配置分离）

前端拆为三个本地文件（均**无 CDN 依赖**）：`index.html`（结构）/ `styles.css`（样式）/ `app.js`（逻辑）。
采用「左侧会话目录 + 右侧对话区 + 左下角设置入口 / 居中弹框」三段式：

- **左侧只放会话目录**（对标 WorkBuddy 的会话列表形态；不再承载任何配置表单）：
  - 顶部品牌区（渐变 Logo + 产品名），底部信息条；
  - 搜索框（跨工作空间按会话名过滤，无匹配的工作空间自动隐藏）；
  - **工作空间树**：每个工作空间一行组头（📁 名称 + 会话数角标；hover 出现
    「＋ 新建会话 / ⚙ 设置」；点击组头折叠 / 展开该工作空间），
    其下列出会话行（两行排版：会话名 + 当前会话绿点 ● / 相对时间如「16 分钟前」；
    hover 出现 ✎ 重命名 / 🗑 删除；点击切换会话）；
  - 底部「➕ 工作空间」（输入文件夹地址，留空用默认 `~/.dsone`）与「导出对话」；
  - 组头的 ⚙ 会直接打开设置弹框的「会话 → 工作空间」面板。
- **左下角「⚙ 设置」**（侧栏底部信息条左侧）：点击弹出居中设置弹框，左侧是分类标签、
  右侧是对应表单，一次只显示一个面板；点遮罩空白处 /「关闭」/ Esc 均可收起，
  重新打开时停留在上次分类。窄屏（≤760px）下侧栏变抽屉，另外在左下角显示一个圆形
  ⚙ 浮标以便一键直达；弹框铺满窗口、分类标签变为横向滚动条。分类如下：
  - **会话 → 工作空间**：当前工作空间的文件夹地址展示行（外部工作空间标 📁，默认位置标 🏠）；
    「工作空间文件夹地址」输入框 +「📂 打开/创建为工作空间」按钮（回车也可提交）——
  填入任意文件夹即可把它作为工作空间，dsone 会在其中建 `.dsone/sessions/` 存放会话；
  工作空间名称（可改名）、删除工作空间（外部只删 `.dsone/`，保留你的文件；
  默认工作空间则清空 `sessions/` 下全部会话）；状态行实时反馈保存结果。
    注：早期版本曾支持「工作空间级系统提示词 + 挂载文件」（项目级配置），现已从 UI 移除、回归容器；
    如需仍可经 `/api/project/update` 直接写 `system_prompt` / `files`（后端能力保留）。
  - **模型与调用 → 模型配置**（model_id / api_base / api_key + `disable_thinking` /
    `reasoning_budget_tokens`（思考预算，到点收束转正文）+ 测试连接 +
    **一键设置模型**：点「获取列表」从 api_base 拉取可用模型，下拉选中即自动填入并保存）、
    **采样参数**（`max_tokens` 默认 10240 / temperature + 任务清单执行前确认开关；
    旧版本保存在浏览器里的 1024 默认值会在首次加载时自动升级一次，用户之后手动改回的值不再被覆盖）、
    **上下文策略**（单一管线：完整历史 → 压缩阈值（默认 22000 token）冻结摘要分叉 → 窗口硬上限强制裁剪，`compression_threshold` 等参数可实时调整并随对话生效）。
  - **Agent → Agent 工具**（动态：随服务端 `config.json` 的 `tools.*` 自动列出每个工具 —— 当前含
    `bash` / `code` / `run_tasks` / `orchestrate` / `websearch` / `webfetch` / `search_history` / `schedule_task` / `memory`，新语言运行时在 `code.runtimes` 加记录即可；每张卡显示
    「服务端：开/关」+「本会话：开 · 生效中 / 未生效（服务端关）/ 关」两个徽标、本会话启用开关、可编辑的服务端参数与「保存」按钮）、
    **MCP 服务器**（增删 / 编辑 / 测试外部 MCP 服务器，展示连接状态与已发现的工具名）、
    **Skills**（技能清单 / 安装 zip 或粘贴 SKILL.md / 启停 / 查看编辑，文件落 `.dsone/skills/`；
    每次切进该页按当前工作空间重新拉取）、
    **提示词**（角色设定 + 七个工具使用指南，留空保存 = 恢复代码默认）。
  - **工作空间 → 目录权限**：工作空间根及子树自动可写；额外目录、权限模式、
    `deny/ask/allow` 规则与 `denyWrite/denyRead` 都在这张卡片里配置
    （对齐 Claude Code，见「文件权限」节）。
  - Agent 工具 / MCP / Skills 全局配置 / 提示词 / 目录权限里写服务端的值经
    `POST /api/config`、`POST /api/mcp`、`POST /api/skills/config`、
    `POST /api/workspace_settings`、`POST /api/permissions` 落盘并热重载；技能文件本体走
    `POST /api/skills/install|delete|toggle`（写进 `.dsone/skills/`，不进 config.json）；模型 / 上下文 / 采样等本机设置存浏览器
    localStorage，仅本机生效，「恢复默认」回退到服务端 `config.json` 默认值。
- **「🔧 拆分执行」按钮**（输入框右侧）：把输入框里的复杂需求**拆分成多个子任务**并依次执行。
  点击后弹出任务面板，先由大模型把需求规划成任务清单（可勾选要执行哪些），点「▶ 执行选中」即
  **逐任务串行执行**：每个子任务都会应用上面的上下文策略、流式返回，并把上一步结果累积进上下文，
  最终整体结果落盘，可继续对话。执行中可点「停止」中断（完成当前子任务后停止后续）。
- **右侧会话主区域**：对话气泡、流式渲染、**Markdown 渲染**（代码块 / 表格 / 列表 / 引用等，已做 XSS 转义）、
  停止 / 清空、单条保存与整段导出；每条消息下方有「带入上下文」勾选框（默认勾选，取消即不发给模型）。
- 顶栏「上下文」徽标会显示本轮实际发给模型的处理方式（如「完整历史 · 前缀稳定」/
  「冻结摘要分叉 · 复用冻结摘要」「⚠ 窗口保护强制裁剪」/「已排除 N 条」），
  悬停 tooltip 显示后端档案、估算历史 token 与计算身份指纹；由后端 `context` SSE 事件驱动。
- 窄屏（≤760px）下侧边栏自动变为可滑出的抽屉（点「☰ 会话」展开）。
- **「Agent 工具」面板**（⚙ 设置 → Agent → Agent 工具，默认关闭）：逐一列出生效配置
  的 `tools.*` 中各工具（当前 `bash` / `code` / `run_tasks` / `orchestrate` / `websearch` / `webfetch` / `search_history` / `schedule_task` / `memory`），每张卡可勾选
  「本会话启用」（状态存浏览器 localStorage），随 `/api/chat` 以 `tool_states` 发给服务端；
  **只有服务端总开关与本会话开关同时打开**，本轮才会把该工具的 schema 挂给模型
  （如 `run_bash` 执行统一 shell 命令、`run_code` 执行代码、`websearch` 联网查资料、
  `webfetch` 打开具体网址读正文）。执行侧还有一道校验：模型即便从历史里照抄已关闭的
  工具名，也会在分发前被拦下并收到明确的「本轮未启用」提示。卡片内的服务端参数
  （超时 / 输出截断 / 黑名单 / 白名单 / 根目录 / 搜索结果数 / 搜索接口 / 抓取体积与跳转等）**可直接编辑保存**，
  经 `POST /api/config` 按白名单校验后写入用户级 `~/.dsone/config.json` 并热重载；参数最终解释权仍在服务端。
  面板标题行显示当前生效配置路径，右侧「刷新配置」按钮可跳过前端缓存重新拉取。
  执行过程以 **工具调用卡片**形式实时展示在助手气泡上方（命令或搜索关键词、
  执行中 / ✓ 完成 / ⚠️ 失败、退出码与输出 / 命中条数，
  **输出默认折叠、执行中也不自动展开**——摘要行已给出工具名 / 状态 / 命令预览，
  想看 stdout 再点开）。详见下节。

> **消息 ID**：每条对话消息（`context.json` 的 `messages` 数组元素）都带有稳定 `id`——
> 前端创建时生成（`crypto.randomUUID`），后端在存取时兜底补齐，便于后续引用、定位与差异对比。

## 工作空间（文件夹地址）与会话（时间命名的文件夹）

**工作空间本质上就是一个文件夹地址；数据统一收在其中的 `.dsone/`，会话再收进 `.dsone/sessions/` 里，按「当前时间」一个会话一个文件夹。**

```
# 未指定：默认工作空间就是用户目录的 .dsone/ 本身
~/.dsone/
├── registry.json                   # 工作空间登记表（默认 + 外部；存改名/提示词/挂载文件）
├── settings.json                   # 工作空间级设置（可写目录白名单）
├── skills/                         # 技能目录（与会话容器平级）
└── sessions/                       # ★ 会话容器：多出来的这一层
    └── 2026-10-25_16-56-42/        # 会话文件夹（以当前时间命名，同秒重名加 _2 序号）
        ├── .workspace.json         # 会话元信息 {session_id, name, created_at, updated_at}
        ├── context.json            # 对话上下文 {session_id, created_at, messages[]}
        ├── agent-history.json      # 该会话的 Agent 思考 / 工具轨迹（刷新后可回放）
        └── 报表.html …             # 会话产出的文件产物也直接落在这里

# 指定文件夹地址：以该文件夹为工作空间，dsone 数据聚在其中的 .dsone/ 里
D:/code/myapp/
├── （你自己的文件，dsone 一律不碰）
└── .dsone/
    ├── skills/                     # 其它模块与会话容器平级
    └── sessions/
        └── 2026-10-25_16-56-42/    # 同一套会话文件夹布局
```

> **旧目录**：更早的版本先后用过 `~/dsone_projects/<id>/{project.json, sessions/}`、
> `~/.dsone/<时间戳>/.dsone/` 与 `~/chat_workspaces/<时间戳>/`（单层）三代布局，均已废弃：
> 代码只保留当前的 `.dsone/sessions/` 结构，旧目录不会被自动读取、迁移或删除
> （存废由你决定）。
>
> **会话层的由来**：会话原先直接放在 `.dsone/<时间戳>/`，与 `skills/`、`settings.json` 平级。
> 现在多包一层 `sessions/`，以后在工作空间里加其它模块直接放 `.dsone/` 下即可，
> 与会话互不干扰。新版**只读** `.dsone/sessions/<会话>/`；旧位置的会话文件夹会原样
> 留在磁盘上但不再显示（不做自动迁移，也不自动删除）。

要点：

- **工作空间 = 文件夹**：可以是项目源码目录等任意位置；不指定则用默认的 `~/.dsone`。
- **会话 = `sessions/` 下时间命名的文件夹**：未命名时显示名自动取首条用户消息（可在树里 ✎ 重命名，
  写入 `.workspace.json`）；上下文、Agent 痕迹、保存的产物都聚在会话文件夹内，
  删会话即删整个文件夹。
- **删除安全性**：删除**外部**工作空间时，只删 `<root>/.dsone/`（含 `sessions/` 全部会话），
  **文件夹里其它文件一律保留**；删除默认工作空间则清空 `sessions/` 下全部会话（数据目录保留）。
- 工作空间元信息（改名 / 系统提示词 / 挂载文件）存 `~/.dsone/registry.json`；
  外部工作空间也登记于此，供下次启动仍能列出（地址失效的不显示）。
- 工作空间 / 会话的 CRUD 全部走 `app/workspace.py`（复用 `_folder_lock` / `_merge_messages` /
  `save_context` / `load_context` / `archive_context` 等，会话 folder 直接传给这些函数）。
- 工作空间级系统提示词注入（后端能力，UI 已不暴露）：`app/prompt.py:build_project_system_prompt`；
  前端通过 `/api/chat`、`/api/tasks` 的 `project`（工作空间文件夹地址）/ `session`（时间文件夹名）
  指定目标，缺失则用默认工作空间 + 新建会话。
- `workspace` SSE 事件扩展字段：`project` / `project_name` / `project_path` / `session` /
  `session_name` / `path` / `name`，供前端同步当前工作空间 / 会话状态。

相关 API：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/api/tree`            | 工作空间树：每个工作空间连同其会话列表一次取回（侧栏树形排版用） |
| GET  | `/api/projects`        | 列出所有工作空间（含 `root` 默认容器路径） |
| POST | `/api/projects`        | 新建 / 打开工作空间：不带 `root` -> 默认 `~/.dsone`；带 `root` -> 以该文件夹为工作空间（幂等） |
| GET  | `/api/project?path=`   | 取单个工作空间条目（含 `external`、`session_count`） |
| POST | `/api/project/update`  | 更新名称 / 系统提示词 / 挂载文件（存登记表） |
| POST | `/api/project/delete`  | 删除工作空间（外部只删 `.dsone/`，保留用户文件；默认则清空 `sessions/` 下的会话） |
| GET  | `/api/sessions?project=` | 列出某工作空间下所有会话（读 `.dsone/sessions/`） |
| POST | `/api/sessions`        | 新建会话（在 `sessions/` 里按当前时间建文件夹，返回含 `folder`） |
| GET  | `/api/session?project=&id=` | 取单个会话（含 `messages`、`folder`） |
| POST | `/api/session/rename`  | 重命名会话（写 `.workspace.json`） |
| POST | `/api/session/delete`  | 删除会话文件夹 |

## 系统配置（config.json）

配置分两层，**同一时刻只有一份整份生效**（不做逐段叠加），代码默认值永远兜底：

| 层 | 路径 | 作用 |
| --- | --- | --- |
| 用户级（生效） | `~/.dsone/config.json` | 所有设置面板的保存目标；**存在时整份生效** |
| 项目根（兜底 / 模板） | `<dsone>/config.json` | 用户级文件不存在时才加载；首次保存后变成只读兜底 |
| 代码默认 | `app/config.py` | 缺字段时逐段 deep merge，保证服务起得来 |

- 首次从任一设置面板保存时，会把项目根 `config.json` 的**完整内容**复制成
  `~/.dsone/config.json` 的基底，再叠加本次改动。这一步很重要：前端一次只提交
  `tools` 段，若直接新建一份只有 `tools` 的文件，`model` / `context` /
  `permissions` / `mcp` / `skills` / `prompts` 会全部丢失。
- 之后所有保存（Agent 工具 / 提示词 / MCP / Skills / 目录权限 / 审批「永久允许」）
  都只写 `~/.dsone/config.json`，项目根 `config.json` 不再被写入，改它也不会生效。
- **回退办法**：删掉 `~/.dsone/config.json` 并重启服务，即回到项目根配置。
- 可用环境变量 `DSONE_USER_CONFIG_PATH` 覆盖用户级路径（多实例部署 / 自测隔离），
  只影响当前进程；单元脚本与 CDP 冒烟靠它把写入引到临时文件，不碰真实配置。
- 用户级文件存在但 JSON 损坏时，服务打印原因并临时回落项目根配置，
  `GET /api/config` 的 `load_error` 会带出诊断，不会让服务起不来。
- 配置仍是**进程级全局单例**，不按工作空间隔离：按工作空间切换会让并发请求互相
  串味，还会让 L0 文本 / `compute_identity()` 指纹漂移、打废前缀缓存。注入给模型的
  【命令环境】里给的配置路径会随生效层自动切换，模型读到的始终是真正生效的那份。
- `GET /api/config` 额外返回 `config_path` / `config_source` / `user_config_path` /
  `project_config_path` / `load_error`；Agent 工具面板标题行会直接显示生效路径。

> **本机覆盖层**：两层 `config.json` 都含本机绝对路径（`allowed_roots` / `python_path` /
> 运行时 `exe` / MCP 脚本 / 内网 SearXNG 地址），项目根那份已在 `.gitignore` 中排除，
> `~/.dsone/` 也不入库。共享模板是 `config.example.json`（字段结构完全一致、值全部中性）：
> 新机器部署时 `cp config.example.json config.json`，再按本机环境补路径即可。
> 这样项目可安全共享 / 迁移，也不会把个人目录写进版本库。

生效配置包含以下段落：

- `model`：模型默认配置（`model_id` / `api_base` / `api_key` / `disable_thinking` /
  `reasoning_budget_tokens`），覆盖 `/api/config` 与 `app/llm.py` 的默认值，也作为
  前端「模型配置」面板的默认值。
  - `reasoning_budget_tokens`（默认 `3072`，`0` = 不启用）：开启 thinking 时每次
    请求允许模型最多用多少 token 思考，走 llama.cpp b9982+ / KVMem fork 的
    `reasoning_budget_tokens` 请求级字段。思考原本与正文共用 `max_tokens`，长工具
    循环里会膨胀到把预算吃光；限流后正文预算独立，`max_tokens` 只需当安全上限。
    这是**采样参数**、不进 chat template / `compute_identity`，改它不会打废 KV
    前缀缓存。服务端不认该字段时自动去掉它重试（保留 thinking 开关）。
  - **自动续写默认关闭**：`app/agent_loop.py` 的 `AGENT_MAX_CONTINUE` 与
    `app/server.py` 的 `TASK_MAX_CONTINUE` 均为 `0`；回答撞到 `max_tokens` 时只
    下发 `truncated` 标记，由用户显式发送「继续」。代码路径保留，把常量改回 `3`
    即可恢复旧行为。
  - **半成品不进上下文**：`_strip_text_tool_calls()` 连被截断的未闭合
    `<tool_call>` / `<function_calls>` 残片一起剥掉；`_extract_text_tool_calls()`
    同时兼容 Qwen 系 `<invoke name=...>` + `<parameter name=...>`，非收尾轮照样
    能兜底解析成真实调用。`_is_unfinished_answer()` 命中任一条即判定：占位本身、
    文本工具调用标记、超长正文混入 `<think>` / `</think>` 残片、正文与
    `reasoning_content` 同源（公共前缀 ≥500 且 ≥70%，或 ≥2000 字符且等间隔短
    片段在**跨轮累积**思考文本中命中率 ≥60%），以及「`length` + 本轮有思考 +
    正文是续写残片」的组合。命中后原文走 `delta_retract`（带 `unfinished`）SSE
    旁路进入折叠思考块，气泡 / `context.json` 只留短占位
    `UNFINISHED_ANSWER_PLACEHOLDER`。
    **工具轮（带 `tool_calls`）同样判定**：只撤回 UI 显示是不够的，半成品正文
    必须从 `assistant(tool_calls)` 里清空，否则后续每轮请求都背着它（2026-11-21
    13:01 实测 21726 字符残片把上下文从 1.5 万撑到 20 万字符）。
    最后一层组合判据覆盖「thinking 预算耗尽后在 content 里**新写**一段草稿」——
    它与 reasoning 片段重合率仅 0.089，单靠重合率会漏判（13:11 实测 24437 字符）。
    **单纯的 `finish_reason=length` 仍不算半成品** —— 正常长答案被截断时已写出
    的部分必须保留，否则用户发「继续」模型接不上。
  - **结束状态落盘**：`done` 事件触发 `save_agent_history` 写 `completion` 段
    （`truncated` / `unfinished` / `finish_reason` / `continue_rounds`）。以前这些
    只走 SSE，刷新后 `end_reason` 仍是 `completed`、复盘查不出哪一轮撞墙；现在前端
    `renderAgentTrace` 回放时按它还原提示条。该段纯展示，不回喂模型。
  - `disable_thinking`（配置文件里为 `false`，代码内置回退仍为 `true`）：设为 `true`
    时关闭 qwen3 系 thinking 模型的思考输出（llama.cpp / vLLM 透传
    `chat_template_kwargs`）。当前配置开启 thinking，模型在工具轮里生成的
    `reasoning_content` 会实时以 `reasoning` SSE 事件推给前端，渲染成「💭 思考过程」
    折叠块，并写入 `agent-history.json`（刷新后按消息 id 回放）。服务端不认该字段
    时自动降级重试（去掉参数再发一次）。
  - **内部辅助调用不受此项影响**：上下文摘要（`max_tokens=512`）与任务规划
    （`max_tokens=1024`）经 `call_llm` 一律强制关闭 thinking，避免小预算被思考耗光
    拿到空结果；主对话、自动续写轮、子任务则统一跟随本开关，保证同会话内 chat
    template 前缀一致、KV 缓存不分叉。
  - **改此值会让 `compute_identity` 指纹变化**，所有历史会话下一轮 KV 前缀缓存必然
    全 miss 一次，属预期行为。
- `context`：上下文管理策略（见下节）。
- `tools`：Agent 工具配置（`bash` / `code` / `run_tasks` / `orchestrate` / `websearch` / `webfetch` /
  `search_history` / `schedule_task` / `memory`，见「Agent 工具」节）。
  `bash` / `websearch` / `webfetch` 默认关闭（前者高危、后两者联网），其余默认开启
  （本地只读 / 受控）；`code.runtimes` 是运行时注册表（id / exe / ext / template）。
- `cli`：外部 CLI 注册表（登记经 `run_bash` 裸调用的 CLI：名称 + 用途注入系统提示词，
  具体用法由关联的 `SKILL.md` 经 `load_skill` 按需加载，见前端「CLI 注册表」面板）。
- `steering`：回合内引导（`enabled` / `max_pending` / `max_chars`，见「回合内引导（Steering）」小节）。
- `permissions`：文件系统权限（`defaultMode` / `additionalDirectories` / `allow` /
  `ask` / `deny` / `filesystem.{allowWrite,denyWrite,denyRead,allowRead}` /
  `approval_timeout_seconds`），对齐 Claude Code，见「文件权限」节。
  默认 `acceptEdits`，工作空间根及其子树自动可写。
- `mcp`：MCP 服务器配置（`enabled` / `timeout_seconds` / `max_result_chars` /
  `context_mode` / `inline_limit` / `mcpServers`，见「MCP 服务器」节）。默认关闭，
  `mcpServers` 为空对象；`context_mode` 默认 `auto`（工具数 ≤ `inline_limit`（默认 6）
  时全量挂载，超过则只挂 1 个按需发现元工具），可设 `discover`（永远只挂元工具）
  或 `inline`（旧行为）。服务器用市面通用 JSON 格式，启动时归一化成内部 `servers`
  列表（不单独落盘）。
- `skills`：Skills 全局配置（`enabled` / `include_global` / `max_content_chars`，见「Skills」节）。
  默认开启，关闭后不挂 `load_skill` 工具；**技能文件本体不在这里**，
  一律放在 `.dsone/skills/<名称>/SKILL.md`。
- `prompts`：提示词覆写（`system_prompt` / `bash_tool_prompt` / `code_tool_prompt` /
  `run_tasks_prompt` / `orchestrate_prompt` / `websearch_tool_prompt` / `webfetch_tool_prompt`，共 7 个在用的字段）。
  **空串 / 不写 = 回落 `app/prompt.py` 的代码默认值**，
  非空才生效；「提示词」面板里留空保存即可一键恢复默认。
  已删除 `mcp_tool_prompt` / `skill_tool_prompt`：两者早就不注入上下文，用法分别由
  `mcp_tools` 元工具与各工具 schema、`load_skill` 的 description 承载；旧文件里残留的
  这两个键会被忽略，不再出现在面板，也不接受写入。
- `notify`：飞书推送（企业自建应用机器人，`app/notify.py` 使用）：`enabled` / `app_id` / `app_secret` /
  `open_id` / `base_url`。`enabled=false` 或缺 `app_id` / `open_id` 时模块整体静默，不影响主流程；
  推送在 daemon 线程里发，失败只打日志。触发点：对话回合完成（`chat_done`）、权限审批等待
  （`approval_required`）、定时任务完成（`job_done`，支持 jobs.json 任务级 `notify.feishu` 字段覆盖全局）。
`app/config.py` 在启动时读取**生效配置**（用户级优先，缺失回落项目根）；文件缺失或字段不全时
回退到内置默认值，不会让服务起不来。
直接手改任何一份 `config.json` 都**不会自动热生效**：可点「Agent 工具」面板右上「刷新配置」
（`POST /api/config/reload` → `reload_config()`，免重启），或在任一设置面板点「保存」
（`POST /api/config` / `POST /api/mcp` / `POST /api/skills/config` → 白名单校验 →
原子写回用户级配置 → 热重载）。「刷新配置」会同时清掉前端配置缓存并重建工具卡片，
但会丢弃面板里未保存的编辑。
工具字段白名单在 `app/config.py:_TOOL_FIELD_SCHEMA`（类型 / 范围钳制 / URL 协议校验），
MCP 服务器字段白名单在 `_MCP_SERVER_FIELDS`，Skills 配置白名单在 `_SKILLS_FIELDS`，
提示词字段白名单在 `_PROMPT_FIELDS`。

> HOST / PORT 仍由环境变量控制（`CHAT_PORT` 覆盖默认 4466），不放在 JSON 里。

## 上下文分层管线（拆给大模型）

长对话会喂爆模型上下文窗口。后端在发请求**之前**按 `config.json` 的 `context` 段
处理消息列表，只把「管理后」的上下文交给模型；前端显示与 `context.json` 存盘仍是完整历史
（瞬时处理，不改写用户历史）。

所有推理后端（KVMem / llama.cpp / vLLM / SGLang / Ollama / LM Studio / DeepSeek API）的
KV 缓存**共同分母**只有一条：从 token 0 起逐位一致的前缀 + 一致的「计算身份」（模型 /
tokenizer / chat template / 工具 schema 顺序）。差异只在缓存作用域与是否允许非前缀复用。
因此上下文组装按四层管线组织，**L0/L1 一旦发出永不改写，L3 的位置也必须冻结**：

| 层 | 内容 | 规则 |
|---|---|---|
| **L0 固定前缀** | system 提示词 + L3 运行说明 | 只在**浅拷贝**上追加 L3，不写回存盘历史；没有 system 时补一条代码默认 |
| **L1 固定历史** | append-only 历史消息 | 不重排、不抽掉；相邻同角色合并在管线层做一次（确定性） |
| **L2 受控分叉** | 冻结摘要 / 中间段裁剪 | 只在会话边界触发一次，之后回到 append-only |
| **L3 运行说明** | 工具指南、项目级设定 / 挂载文件清单、排除声明 | **冻结在第一条 system 末尾**，位置不随轮次移动；内容真变化才损失一次命中 |

> **两个踩过的坑**（都会导致每轮 0 命中）：① 把项目级设定拼进 system 且随
> `messages` 一起存盘 → 下一轮又拼一次，system 每轮变长；② 把 L3 挂到
> **最后一条 user 尾部** → 下一轮该 user 变成历史时尾巴消失、改挂到新的末尾
> user，相邻两轮在上一轮 user 中途分叉，后面所有 token 全废（即使 L3 内容
> 一个字没变）。KVMem 还会把末尾 user 整体当 query 不复用其 KV，长文本放
> 那里本身就进不了可复用前缀。现改为浅拷贝冻结在 system 末尾，重复注入也
> 基于 `_runtime_base` 重建、不会累加。工具 schema 顺序固定为
> `bash → code → run_tasks → orchestrate → websearch → webfetch → search_history → schedule_task → memory → load_skill → MCP`
> （`server.py:_TOOL_ORDER`），顺序本身属于计算身份。`load_skill` 由 `skills_ctx` 单独
> 驱动、恒为最后一个内置工具，新增内置工具插在它之前，否则 `compute_identity` 的
> 工具名顺序会与实际 `tools=` schema 顺序错位。

单一管线（system 始终保留在最前）：**完整历史 → 压缩阈值触发冻结摘要分叉 → 窗口硬上限强制裁剪**。

1. **完整历史** —— 默认不裁剪、不摘要，完整历史交给后端 KV 缓存。
   「带入上下文」逐条开关：保留消息位置、正文换成固定占位符，并在 L3 追加排除声明
   （旧 `drop`「直接抽掉」行为已移除，它会打断前缀，徽标曾提示 `prefix_stable=false`）。
2. **冻结摘要分叉** —— `history_tokens` 超过 `compression_threshold`（默认 22000 token；
   0 = 不限制、只留窗口硬上限）时生成一次摘要并按会话目录落盘冻结
   （`<会话目录>/context-summary.json` 记录 `fork_index` / `summary_text` / `segments`），
   分叉点固定后每轮只追加新消息、摘要逐字不变；只有上次分叉后的近期消息再超
   `summary.trigger_tokens` / `trigger_turns` 才生成新分叉（只损失一轮命中）。
   **不再每轮重算摘要**（旧行为每轮改前缀且每轮多一次 LLM 调用）。
   设 `summary.freeze: false` 可回到无状态旧行为。
3. **窗口硬上限强制裁剪** —— `history_tokens` 接近后端 `max_context` 时强制
   truncate 避免 vLLM / llama.cpp 直接 400；`truncate` 段参数（`keep_head_turns` /
   `max_history_turns` / `max_history_tokens` / `reserve_response_tokens`）同时作为摘要生成
   失败时的兜底：保留 `keep_head_turns` 条最早的稳定锚，超限时**只丢中间段**
   （旧实现从最早消息开始丢，等于每轮把前缀作废）。

旧 `context.strategy`（passthrough / auto / truncate / summary）不再是独立选项：passthrough /
summary 等价于「阈值下完整历史 + 阈值上冻结摘要分叉」，auto 已移除，truncate 并入硬上限与
摘要失败兜底；旧配置里的 `strategy` 键仅为兼容保留（仍被读取），新配置用 `compression_threshold`。

### 工具结果的跨轮历史（`context.tool_history`）

Agent 循环内 `assistant(tool_calls)` / `role=tool` 本来就是标准协议形态，但过去只在
**当轮**回喂模型，存盘只落最终那段文字；下一轮看不到上轮真实 stdout，追问时容易顺着
旧结论编。现在本轮轨迹按标准协议写回 `context.json`（`app/tool_history.py`），同时在
发请求前做三层体积治理：

| 手段 | 配置 | 说明 |
|---|---|---|
| 紧凑化 | `max_result_chars`（2000）/ `max_arguments_chars`（1000）/ `head_ratio`（0.6） | 结果保首尾 + 固定省略标记，JSON 结构保持合法；**参数超长只裁短字符串值、保留真实字段名**（旧实现整体换成 `{"_note": ...}`，会被模型当参数模板照抄）。全文仍在 `agent-history.json`（context offloading）。**只作用于历史副本，本轮回喂模型仍用完整结果** |
| 旧结果占位 | `keep_recent_rounds`（2，0=关闭） | 只留最近 N 轮完整结果，更早的换成固定占位符，**只占位化 `role=tool` 正文，不动 `assistant(tool_calls).arguments`**。**保留消息数量、角色序列与 `tool_call_id` 配对**，不删除消息；占位化写回磁盘后永久稳定，每轮最多分叉一次 |
| 配对保护 | 始终开启 | 一个 API round（assistant + 其全部 tool 结果）是裁剪原子单位；`truncate` 边界自动对齐到组尾，所有管线出口再统一补齐/降级孤儿消息，换严格后端也不会 400 |

配置总开关 `enabled`（默认 `true`），关掉即回到旧行为。落盘消息带稳定 id
（`<assistant_id>:tc:N` / `:tool:<call_id>`），`save_context(merge=True)` 按 id 去重；
前端可能先于后端落盘把最终答案写进去，因此最终 assistant 带 `_insert_after` 提示，
merge 时会自动移到本轮轨迹之后（该字段不落盘）。普通 chat 模式（不挂工具 schema）经
`sanitize_messages` 把历史轨迹降级为带出处的文本附注，不再发送无配对的 `role=tool`。

`context` SSE 事件会回显 `tool_history`（含 `history_rounds`）便于排查。前端回放与导出
跳过这些协议消息——工具卡片仍由 `agent-history.json` 的痕迹渲染。

**前端内存同步**：前端的 `messages` 只含它自己渲染的 user/assistant，不知道后端
finally 往磁盘写了轨迹。若不加处理，**同一页面连续对话**时下一轮请求会把轨迹丢掉
（刷新页面才恢复）。`/api/chat` 入口因此会 `load_context(folder)` 并用
`tool_history.merge_disk_trace()` 按 `assistant_id` 精确补回：只补协议消息、只挂在
所属最终 assistant 之前、刷新过的请求不重复插入、无所属 assistant 或被用户排除的
消息不补，避免产生孤儿 `role=tool`。

**用户消息即时落盘**：`/api/chat` 入口在 SSE 响应之前调用
`workspace.persist_incoming_user()`，只把本轮新增的 user 消息追加进 `context.json`
（磁盘为空的新会话连 L0 system 一起写，保证 system 恒为第一条）。绝不整批 merge ——
前端带来的 `system(id=sys)` 与磁盘里冻结的 L0 版本内容可能不同，按 id 覆盖会打废
前缀缓存。工具跑几分钟、流中断甚至进程崩溃，用户问了什么都不会丢。

**同会话串行**：前端 `send()` 在 `tasks.size > 0` 时拦截并禁用发送按钮（输入框仍可
打字）；服务端按会话目录做互斥兜底，冲突返回 HTTP 409，前端回滚这一轮的气泡与输入。
旧请求被停止 / 已收尾 / 超时 15 分钟视为陈旧锁，点「停止」后可立即重发。
`run_tasks` 的并行子任务在单条请求内部执行，不受影响。

**历史完整输出的取回**：`role=tool` 消息顶层带 `call_id`，其 `content` 内注入
`_history`（`call_id` / `msg_id` / `file` = agent-history.json 绝对路径 / `command` /
`path` / `hint`）。chat template 只渲染 content，所以定位信息必须放在这里模型才看得见。
需要全文时用 `run_bash` 按 `_history` 读文件，在 `by_message[msg_id].tools` 里按
`call_id` 取 `stdout` / `stderr`（system / bash 提示词里有命令模板）；占位符同样带
定位信息。全文始终不进上下文，与「diff 走旁路」是同一条铁律。

**参数占位符照抄的根除（2026-11-15）**：旧版衰减会把旧轮
`assistant(tool_calls).arguments` 替换成没有任何真实字段的 `{"_note": ...}`，模型
下一轮会把它原样输出成一次无效调用（会话 22-24-47 / 22-51-37 各复现一次，
「你有哪些 java 环境」的第一条 `run_bash` 因此失败）。现在衰减不再动参数，
`compact_arguments()` 也改为裁短但保留字段名；对已经落盘的旧会话，
`restore_legacy_argument_placeholders()` 从同轮 `role=tool` 的 `_history.command`
取回当时命令，把 `_note` 幂等还原成 `{"command": ...}`（取不到命令的拦截错误轮次
用一条无害哨兵）。`is_arguments_placeholder()` 仍保留为执行侧兜底。

**首轮强制工具调用**：`tools.bash.force_tool_call_on_action`（默认 `true`）。实测
本地 27B 模型即使 system 里写死「执行类请求必须先调工具」，仍可能
`finish_reason=stop` 直接编出「已修改并验证」。因此对命中动作/本机对象意图的
**首轮**请求发 `tool_choice="required"`（llama.cpp 实测支持），后续轮次恢复 `auto`。
纯闲聊与知识问答不受影响；关掉该开关即回到纯提示词约束。

**命令输出编码**：`run_bash` 的 `Popen` 保持 bytes 模式，由 `tools._decode()` 做
UTF-8 严格解码 → GBK 回落 → 替换符兜底。Windows 下 `text=True` 会按 cp936 解码
Git Bash 的 UTF-8 输出，中文会变成「鏃╀笂濂藉憖」。

**执行中卡片兜底**：工具卡片只在 `tool_result` 到达时收尾，流异常断开时会永久停在
「执行中…」。`send()` 的 finally 里对未完成的请求统一标为「已中断」并移除停止按钮
（`后台运行` 状态不误伤）；心跳超过 30s 会在状态里提示可点停止。

token 估算采用 CJK 感知的启发式（中文约 1 token/字、英文约 4 字符/词），用于预算决策，
非精确计数；`assistant(tool_calls)` 的 `function.arguments` 也计入预算。

### 后端能力档案（CacheProfile）

`app/cache_profile.py` 只读探测 `/props`（llama.cpp 系共有端点）、
`/v1/models`（KVMem / vLLM / SGLang / LM Studio）、`/get_model_info`（SGLang）、
`/api/tags`（Ollama），DeepSeek 按 host 直接判定；带 90 秒进程内缓存，失败降级
`unknown`（按最严格的严格前缀口径处理，`GET /api/config` 的 `backend_profile`
随响应返回，前端在每轮请求日志的「上下文」详情中展示）。

> **KVMem 双判据**：旧 fork 的 `/props` 带 `kvmem` 字段；新版
> `radiance-kvmem-server`（radiance 1.17.0 实测）不再暴露该字段，
> `/props.kvmem` / `/kvmem` 均 404、`/metrics` 也无 kvmem 指标，改由
> `/v1/models` 的 `owned_by="radiance"` **且** `capabilities` 为非空字典来识别。
> 两个判据命中任一都返回同一份 `kvmem` 档案（`retrieval` / `process` /
> `passthrough`），`source` 分别是 `props` / `props+models`；标准 llama.cpp
> 与探测失败路径不受影响。回归见 `scripts/test_cache_profile_radiance.py`
> （纯 stub，37 条断言）。

| 后端 | 匹配语义 | 作用域 | 建议 |
|---|---|---|---|
| KVMem | 检索式（token LCP + query 召回） | 进程内 RAM/SSD | 不需要压缩，完整历史最优 |
| llama.cpp | slot 级严格前缀 | slot | 需要 L2 兜底、注意会话亲和 |
| vLLM / SGLang | 块级 / token 级严格前缀 + LRU | 进程 | 必须 L2，`max_model_len` 是硬上限 |
| DeepSeek API | 严格前缀 + 落盘缓存前缀单元 | 集群磁盘 | 完整历史优先 |
| Ollama / LM Studio | 基于 llama.cpp，命中字段常缺失 | slot | 只保证前缀稳定，观测降级 |

无法自动区分时可在 `config.json` 显式覆盖（改完需 `reload_config()` 或重启）：

```json
"cache_profile": { "backend": "vllm", "max_context": 32768,
                   "match_mode": "strict_prefix", "affinity_required": false }
```

### 缓存命中统计（多口径）

`app/llm.py:cache_stats_from_response()` 按可信度依次尝试：

1. `usage.prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`（DeepSeek / KVMem，精确）；
2. `usage.prompt_tokens_details.cached_tokens`（OpenAI / vLLM，精确）；
3. `timings.cache_n` / `timings.prompt_n`（llama.cpp，中等置信）；
4. `timings.prompt_n` 与输入 token 的差值（推断，标 `confidence: low`）。

流式每轮**只发一次** `usage` 事件（usage 与 timings 可能分处不同 chunk），带
`cache {hit_tokens, miss_tokens, hit_ratio, source, confidence}` → 底部状态栏显示命中率
（推断值另标「推断值」），`llm_response` 日志条目也带 `cache`，「📜 日志」逐轮可见。
后端不提供任何字段时不显示徽标，绝不把「无数据」误报成 0%。

#### 流式状态栏：实时速度 + 命中率

`usage` 只在流结束时才到，所以生成过程中的速度由前端按 delta 估算
（`estimateTextTokens()` 与后端 `context_manager.estimate_tokens` 同一套启发式），
取最近 1.5 秒滑动窗口的「窗口内 token 增量 / 窗口时长」，每 250ms 刷新一次；
首片 delta 只有一个样本时显示「测速中…」（避免分母≈0 闪出虚假高速），模型停顿时
窗口时长增长、速度自然回落。状态栏在四种阶段各显示：

| 阶段 | 状态栏内容 |
|---|---|
| 等待首 token | `● 生成中 · ⏳ 等待首 token 1.2s · 上轮缓存命中 87% (…)` |
| 流式输出中 | `● 生成中 · ⚡ 12.4 tok/s · 已输出 ≈86 tokens · 上轮缓存命中 87% (…)` |
| 本轮 usage 到达 | 命中率去掉「上轮」前缀，立即切成**本轮实测值** |
| 就绪 | `✓ 就绪 · 输入 143 · 输出 12 tokens · 缓存命中 87% (…) · 输出 12.4 tok/s` |

llama.cpp 系还会在 `timings` 里返回 `predicted_per_second` / `prompt_per_second`，
`app/llm.py:perf_stats()` 把它转成 `usage.perf`（`gen_*` / `prefill_*`），就绪态优先
显示这个服务端实测值；没有 timings 的后端（DeepSeek / vLLM）退回前端估算平均速度。
悬停状态栏可看完整明细：输入/输出 token、命中口径、服务端生成与 prefill 速度及耗时。
`/api/chat`、agent 子任务、`/api/tasks` 三条流式路径的 delta 都计入实时指标。

日志请求卡与顶栏徽标还会显示**计算身份指纹**（`compute_identity()`，模型 / api_base /
提示词 / 工具顺序的短哈希）——指纹变化即意味着本轮前缀必然失效，便于解释命中率骤降。

### 上下文压缩提示条与落盘（何时压缩过）

压缩**真的发生**时（summary 新建分叉 / 摘要失败兜底裁剪 / 后端窗口硬上限保护
强制裁剪 / truncate 实际丢条），该条助手消息上方出现一条 `.ctx-event-chip`
压缩提示条，直接标出发生时刻，例如：

```
🗜 11-19 16:52:03 · 上下文压缩：丢弃中间 3 条 · 头部锚 2 条
```

悬停可看完整时间、策略、失败原因与压缩前后 token；完整历史（未达压缩阈值）等
未压缩轮次既不显示也不落盘，避免刷屏。

| 环节 | 实现 |
|---|---|
| 事件构造 | `app/server.py:build_context_event()` 把 `ctx_info` 归一成带 `key` / `time` / `kind` 的事件；未压缩返回 `None` |
| 实时显示 | SSE `context` 事件附加 `context_event`（旁路字段）；前端 `renderContextChips()` 插到气泡上方 / 子任务分栏列 |
| 落盘 | `_persist_context_event()` 按消息 id 写 `agent-history.json`：`context`（单值，兼容旧回放）+ `context_events`（按事件 key 累加去重） |
| 历史回放 | `/api/agent_history` 返回 `by_message`，`renderAgentTrace()` 用同一个 `renderContextChips()` 还原提示条 |

消息 id 归属：主 chat 用 `assistant_id`（SSE `assistant_id` 事件下发）；`/api/tasks`
用 `task_start` 下发的 `msg_id`（前端用同一个 id 落盘 `context.json`），所以刷新后
提示条仍还原到对应子任务的分栏列。一轮里多个并行子任务各自压缩时，
`context_events` 会全部保留，不会互相覆盖。

> 铁律：`context` / `context_events` 只存在于 `agent-history.json` 这个 sidecar
> 与 SSE 旁路，**绝不写进 `context.json` 的 messages、工具结果或 tools schema**——
> 否则会改动发给模型的 token 序列，打废 KVMem / 严格前缀缓存命中。

回归自测（含「类方法被缩进吞掉」这类结构事故）：

```bash
python scripts/test_context_events.py               # 类结构 / 事件构造 / 落盘 / 接线
node scripts/test_ui_context_events.js              # 前端纯函数（实时 + 回放）
```

演示与自测：

```bash
python scripts/test_context_pipeline.py           # 单元断言（95 条）
python scripts/test_e2e_context_pipeline.py       # 端到端（需服务 + 本地模型）
```

> P2 服务端参数（`--kvmem-conversations N` / `--kvmem-sink-tokens` / SSD 分层）仍未改动，
> 需要重启模型服务且占内存；多工作空间来回切导致命中下降时再考虑。

### 回合内引导（Steering）：改口但不打废前缀

Agent 正在跑时，输入框里再敲一句（或点输入框旁的「✎ 补充」按钮）会走 `POST /api/steer` 投进当前请求的邮箱，
**不新建 `/api/chat`**（同会话互斥会 409，且两条流基于同一份历史各自生成会让
前缀分叉）。模型在**下一个轮边界**看到这条引导 —— 不打断正在生成的 token 流，
不中止已发起的工具调用，因此是「轮边界级实时」，不是 token 级抢占。

缓存保证（这是本功能的设计前提，改动时别破）：

- 引导只在 `work` **末尾 append** 一条 `role=user` 消息；L0 固定 system（含冻结 L3）、
  L1 历史、本轮已生成轨迹逐位不动，KVMem 的 128-token 块全部仍可命中。新增引导的
  代价与正常追加一条 user 消息等价，不会 0 命中、不污染其它会话。
- 绝不进 L0 / `runtime_blocks` / tools schema / `tool_result.result`；`steering.*`
  是纯服务端内部控制参数，不进任何提示词，因此改开关不影响 `compute_identity`。
  排队回执走 HTTP 响应 + `steering_applied` SSE 旁路事件，只给前端看。
- 消息 id 固定为 `<assistant_id>:steer:<seq>`：`compact_trace` 按发生顺序写进
  `context.json`，下一轮 `merge_disk_trace` 按同一顺序补回，保证
  「模型看见的顺序 == 磁盘顺序 == 下一轮重建顺序」。前端**不**把引导塞进本地
  `messages`（擅自插入会让它漂到工具轨迹之前，制造额外一次分叉）。
- 唯一例外：注入发生在第 0 轮（尚未发出任何 LLM 请求、没有 KV 可损失）时，
  引导并进末尾那条入口 user，合并规则与 `normalize_message_sequence` 完全相同，
  使本轮与下一轮重建结果逐 token 一致。

限制：普通 chat 模式没有轮边界，服务端不注册邮箱、`/api/steer` 返回 404；
`run_tasks` 子任务不继承引导（避免子任务前缀分叉）；长工具执行期间引导会排队，
可配合停止按钮加速。引导若直到回合收尾都未生效，前端明确提示重发，且不落盘。

配置在 `config.json` 顶层 `steering` 段（支持 `POST /api/config/reload` 热生效）：

```json
"steering": { "enabled": true, "max_pending": 8, "max_chars": 2000 }
```

自测：`python scripts/test_steering.py`（69 条，含前缀恒等 / 指纹不变 / 落盘顺序 /
HTTP 路由冒烟 / stub agent 循环 / 静态红线）。

## 拆分成任务执行（plan-and-execute）

当一句需求包含多个步骤时，可将其拆成相互独立的子任务，按顺序执行并累积上下文
（与「拆给大模型」是同一思路的延伸：前者管「历史太长怎么压」，本功能管「需求太复杂怎么拆」）。

- **规划**：`POST /api/plan` 把用户需求 + 已有对话交给大模型，返回结构化任务清单
  `[{ "title": "...", "instruction": "..." }]`；后端 `app/tasks.py:plan_tasks` 对模型输出做
  健壮解析（兼容 ```json 围栏、前后解释文字、title/name/任务、instruction/desc/步骤内容 等键名），
  解析失败则降级为单个任务（整句即指令）。
- **执行**：`POST /api/tasks`（SSE）按选中顺序串行执行：每个子任务 = 「累积上下文（原始需求 + 先前
  子任务 Q&A）+ 本任务指令」→ 应用上下文策略 → 流式调用模型 → 把结果累积回上下文。执行期间推送
  `task_start` / `delta(task_index)` / `task_done` / `context` / `done` 等事件，便于前端实时渲染；
  支持通过 `/api/cancel` 中断。全部完成后把完整上下文写回工作空间，后续对话可自然延续。
- 前端交互：输入框右侧「🔧 拆分执行」→ 弹出任务面板（显示原始需求 + 可勾选任务清单，含全选/全不选/执行选中）
  → 执行时任务卡片显示「执行中…/✓ 完成」，对话区正常流式显示每个子任务的问答。

演示（无需真实模型，用桩函数验证解析与归一化）：

```bash
python scripts/demo_tasks.py
```

## Agent 自主拆分执行（run_tasks）

上一节的「拆分执行」是**用户手动触发**（点按钮 → 确认 → 执行）；本节是**Agent 自己判断**：
面对用户需求，Agent 先评估能不能拆成多个子任务——能拆则自动并行执行、分栏展示，拆完综合回答；
单一诉求则直接回答、不拆（与 `app/prompt.py` 的 `TASK_TOOL_PROMPT` 拆分指南配套）。

- **工具**：`run_tasks`（`app/tools.py` 的 `RUN_TASKS_TOOL_SCHEMA`），参数为子任务清单
  `[{title, instruction, group?}]`；`group` 相同 = 可并行，不同 = 按序执行，**不填默认全部并行**
  （Agent 主动拆分即表示它判断各子任务独立）。
- **执行**：`app/agent_loop.py:run_subtasks` 按 group 分组执行——同组子任务**并发**跑
  （各自独立的 agent loop、独立停止信号、独立上下文），异组按序；子任务可继续使用 bash 等
  其它工具，但**不能再拆分**（防递归）。
- **回喂**：全部子任务完成后，结果（按 `max_tasks`/长度截断）作为 `role=tool` 消息交回
  Agent，由它融合成一份综合回答——不是逐条复述。
- **按需汇总 / 防重跑**：`need_summary` 缺省 `true`（走融合轮）；传 `false` 时直接把各
  子任务结果拼成最终答案、跳过汇总，适合每个子任务本身就是独立交付物的场景。
  父循环的 `rt_executed` 保证整个请求 `run_tasks` 只真正执行一次，二次调用会被劝退。
- **前端**：`tasks_plan` 事件先在右侧抽屉画出任务链，随后 `task_start` /
  `delta(task_index)` / `task_done` 等事件按 **task_index 分栏并排**渲染（同一 group
  左右分栏、各列独立状态与「停止」按钮，与手动拆分执行完全同一套分栏 UI）；
  子任务内部的思考/工具调用也渲染在各自列内。会话流中「⚡ 子任务明细」容器挂在
  父汇总行的 `.col` 内，顺序恒为 **用户提问 → ⚡ run_tasks 工具卡片 → ⚡ 子任务明细 →
  🤖 汇总答案**（实时与刷新回放一致）。**默认收起**：执行期间会话流只占一行
  「⚡ 子任务明细 1/3 · 展开 ▾」，点标题条才展开看每个任务的实时分栏（右侧抽屉
  始终可看进度），完成后也保持收起。
- **单任务停止**：点某一列的「停止」→ `/api/cancel` 带 `task_index` → 只中断这一条
  子任务，其余并行子任务不受影响；停止后该子任务的部分结果仍会交回 Agent 做综合。
- **痕迹**：子任务的思考 + 工具轨迹按**子消息 id** 落盘 `agent-history.json`
  （`task_start` 事件带 `msg_id`），刷新后按 id 回放到对应分栏列。

开启方式与 bash 相同（双保险）：服务端 `config.json` 的 `tools.run_tasks.enabled`
（默认 `true`）+ 前端「Agent 工具 → 任务拆分执行 → 本会话启用」（首次默认开）。

演示（无需真实模型）：

```bash
# 事件链 / 内容隔离 / 真并行（屏障同步）/ 串行批次 / 无效拆分降级 /
# 工具不支持自动降级 / 单任务停止接线，共 30+ 项断言
python scripts/test_run_tasks_stub.py
python scripts/test_run_tasks_advanced.py
```

**真实模型 e2e**（llama-server + 本服务都在跑时）：

```bash
python scripts/test_run_tasks_e2e.py   # 默认连 8090，见脚本头部 BASE
```

## 多 Agent 编排（orchestrate）

`run_tasks` 是「一次拆完、并行分批执行」；`orchestrate` 面向**多阶段有依赖的长任务**：
supervisor 循环「读黑板 → 再规划 → 派 worker → 循环」，worker 用真实工具集执行、结果写回黑板。
适合：先调研后写作、多模块改造、需要分阶段验证的流程、一次拆不完要看中间结果再决定下一步的任务；
一次性可拆完的并行任务仍用 `run_tasks`（更快更省）。

- **工具**：`orchestrate`（`app/tools.py` 的 `ORCHESTRATE_TOOL_SCHEMA`），参数 `goal`（总目标 + 产出物
  与验收标准）、`max_waves`（默认 5，上限 8）、`max_workers`（默认 4，上限 6）。
- **执行**：`app/orchestrator.py:run_orchestration`——supervisor 与 worker 各跑独立 agent loop
  （worker 复用真实工具集：bash / code / websearch 等，但**不能再调 `run_tasks` / `orchestrate`**）；
  黑板落盘 `<会话目录>/orchestration/`（跨波次共享状态与中间产物），支持多波次依赖编排、
  动态改派 / 纠偏、**断点续跑**（失败后基于黑板现状重新规划）。
- **通信（双通道）**：worker 用 `send_message` **直连**同波在跑的 worker，不经 supervisor 中转；
  消息在目标下一轮边界以 `role=user` 追加（复用 `/api/steer` 机制，KV 前缀逐位不动）。
  发送同时写黑板 `events(kind=worker-msg)` 与 `blackboard.agent-communications`，supervisor
  每波只读快照做审计。目标未启动/已结束/邮箱满时消息排队到黑板 `pending_msgs`，该任务启动
  时取走注入（跨波次可达）；始终没被取走的在编排收尾标 `[未送达]`。回执 `delivery` 区分
  `mailbox` / `queued`。`bb_write` 的键值与互发消息会注入后续 worker 的入口上下文（≤1500 字），
  不再只给文件路径。刷新回放靠 `agent-history.json` 的 `orchestration` 段（纯展示、不回喂模型）。
  同一波的邮箱在启动线程前统一预注册，避免 A 抢在 B 的 register 之前发消息被误判成排队。
- **调度健壮性**：超出 `max_workers` 的任务、以及 `depends_on` 指向本波任务的任务，
  都统一登记为黑板 `pending`，由后续波次按依赖自动续跑（deferred 队列），不再永久
  等待或被静默丢弃；`orch_wave` 携带 `instruction` / `depends_on` / `queued` / `running`，
  前端任务行、详情弹层与排队状态据此渲染。黑板读写用跨进程文件锁（`<黑板>.lock`）
  + 唯一的临时文件名，多服务实例并发写不丢键；supervisor 决策以 `assistant` 回写，
  连续 user 变成规范的多轮对话，前缀稳定。
- **不谎报完成**：worker 只有思考占位 / 正文残留文本工具标记 / 被截断时标 `unfinished`，
  supervisor 必须派修正任务重做；解析失败（哪怕正文带 `finish` 字样）不再误当收尾，
  三次失败返回 `parse_failed` 并重试格式纠偏；黑板仍有非 `done` 任务时，即使 supervisor
  输出 finish 也降级 `exhausted`，汇总与 `note` 如实列出未完成项。
- **全局停止**：worker 的停止信号由本任务 `te` 与全局 `stop_event` 合成（`_AnyStop`），
  不带 `task_index` 的取消也能立刻中断在跑的 worker。worker 的 `steering_applied` 等
  展示事件一律带 `task_index`，不会串到父流弹全局提示。
- **回归脚本**：`scripts/test_orchestrate.py`（14 节桩，含跨进程锁与通信全链路）、
  `scripts/test_ui_orchestrate.js`（CDP 桌面 / 390px 窄屏）、
  `scripts/test_e2e_worker_comms.py`（真模型验证 worker 互发 / 直投 / 延迟投递 / 留痕）、
  `scripts/test_e2e_orchestrate.py`（真模型编排主流程，支持 `DSONE_E2E_PROMPT` 覆盖）。
- **限制**：一次请求只允许真正执行一次编排（`orch_executed`）；父循环对 `run_tasks` / `orchestrate`
  共享同一份 diff 快照，编排落盘的改动不会触发二次执行。
- **前端**：worker 子任务与 `run_tasks` 同一套分栏 UI 渲染，编排进度经 `orchestrate` 工具卡片推送。

开启方式同 `run_tasks`（双保险）：服务端 `tools.orchestrate.enabled`（默认 `true`）+ 前端
「Agent 工具 → orchestrate → 本会话启用」（首次默认开）；`tools.orchestrate.max_waves` /
`max_workers` 设波次与单波并行上限。

## Agent 工具（bash / code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory / load_skill / MCP）

除了纯对话，Agent 还能**动手做事**：开启工具后，大模型自己决定何时调用、把结果用于后续
回答（ReAct 式 function calling，`app/agent_loop.py`）。十个内置工具 + MCP 覆盖各类需求：

| 工具 | 能力 | 入口 |
|---|---|---|
| `run_bash` | 在**统一 POSIX shell** 执行命令、读写工作空间内文件 | `app/tools.py:run_bash` |
| `run_code` | 按运行时 id 执行代码本体或脚本文件（Python / Java / Node …） | `app/tools.py:run_code` |
| `run_tasks` | 拆解复杂需求：自动并行 / 分批执行子任务（见上一节） | `app/agent_loop.py:run_subtasks` |
| `websearch` | 联网取证：查最新资料、核实事实，只查网页不改本机文件 | `app/tools.py:run_websearch` |
| `webfetch` | 打开具体网址读正文：HTML 转纯文本，与 websearch 组成「先搜链接 → 再读原文」 | `app/tools.py:run_webfetch` |
| `search_history` | 跨工作空间检索历史会话（含已归档）：匹配会话名 / 归档摘要 / 消息正文，纯本地只读 | `app/tools.py:run_search_history` |
| `schedule_task` | 管理定时任务（cron / 固定间隔）：到点向目标会话注入指令自动跑一轮 agent 回合 | `app/tools.py:run_schedule_task` + `app/scheduler.py` |
| `memory` | 跨会话长期记忆：读写 `~/.dsone/memory/<topic>.md` 主题笔记（偏好 / 项目约定），子串 + 向量双路检索（见「长期记忆」节） | `app/tools.py:run_memory` |
| `load_skill` | 按需列出 / 读取已安装技能的完整说明与附件（见「Skills」节） | `app/skills.py:call_tool` |
| `mcp__<服务器>__<工具>` | 外部 MCP 工具（工具数少时直接挂载） | `app/mcp.py:call_tool` |
| `mcp_tools` | 工具多时的**按需发现入口**：`list` / `describe` / `call` | `app/mcp.py:dispatch_discovery` |

**工具轨迹治理（tool_history）**：本轮的工具调用轨迹以标准 function calling 协议
（`assistant(tool_calls)` + `role=tool`）写回会话历史，让模型下一轮能看到「上轮跑了什么、
stdout 是什么」；同时落盘即紧凑化（单条结果保留首尾 + 省略标记，全文指向
`agent-history.json`）、只保留最近 2 轮完整结果、更早的占位化（`app/tool_history.py`，
`context.tool_history` 段可调），避免历史膨胀打断前缀缓存。

**执行模型：单一 shell 收敛（2026-11-15）**：启动时由 `tools.platform_profile()`
判定一次平台剖面 —— Windows 用 Git Bash、Linux 用 `/bin/bash`（缺失回落 `/bin/sh`）——
之后所有命令都是 `[shell_exe, "-c", 命令]`，两端**共用一套 POSIX 语法**，部署到 Linux
时工具协议与提示词一个字都不用改。剖面冻结进 L0【命令环境】，跨轮逐 token 稳定。
Windows 找不到 Git Bash 时会**明确降级**为 cmd.exe，并把「当前只能用 Windows 语法」
写进 L0 清单，绝不静默回落（历史会话 14-22-52 就是静默回落导致每条 `ls` 都失败）。

`command_type` 不再是「选哪个 shell」，只是兼容别名，全部跑在同一个 shell 里：
不传 / `posix` 为默认；`cmd` 桥接 `cmd.exe /c`（`dir /b`、`findstr`、`reg`，未声明时
命中强 Windows 命令表也会自动桥接）；`powershell` / `python` 把代码本体交给对应
可执行文件。桥接命令会临时设置 `MSYS_NO_PATHCONV=1`，否则 Git Bash 会把 `/c`
参数转成盘符路径、`cmd.exe` 直接进交互模式。长代码一律用 `run_code`，别拼
`python -c "..."`。

**运行时注册表（`tools.code.runtimes`）**：Python / Java / Node 等是**配置层的记录**，
不是一个个 LLM 工具。新增语言只加一条 `{id, label, exe, ext, template}`，不改 tools
schema，因此不触发 `compute_identity()` 指纹变化、不用走「新增工具五处接线」。
`run_code` 把 `code` 写进 `<会话目录>/.dsone/tmp/`（被 diff 的 INTERNAL_NAMES 排除）
再交给解释器，结果与 `run_bash` 同结构，额外回告 `runtime` / `script`；`file` 参数
可执行工作空间里已有脚本，`template` 可自定义启动形式，Maven / Gradle 工程构建仍走
`run_bash`。

**Java 单文件执行（2026-11-15）**：JDK 8 没有 source-file mode（JDK 11 才有
`java Foo.java`），旧实现统一拼 `{java.exe} {临时脚本}`，JDK 8 会把 Windows 路径当类名，
报「找不到或无法加载主类 C:.Users...」；而 javac 又要求 `public class` 名与文件名一致，
所以也不能继续用 `run_code_<hash>.java`。现在 Java 运行时统一走「解析 package +
主类名 → 写 `<ClassName>.java` 到 `<cwd>/.dsone/tmp/java_<call_id>/` →
`javac -encoding UTF-8 -d .` → `java -Dfile.encoding=UTF-8 -cp . <全限定类名>`」，
JDK 8 / 11 / 19 / 21 均实测通过（含中文输出、package、args、file 模式）。javac 取运行时
`exe` 同目录，找不到时回落 PATH；两者都没有（纯 JRE）才回落旧 source-file mode。
`template` 非空时完全尊重自定义，不走自动编译。

三个桥接路径是**启动期平台剖面的内部兜底**，由服务端自动探测，**不再出现在设置面板**：
`tools.bash.bash_path` / `powershell_path` / `python_path` 仍可在 `config.json` 里手工指定
（既接受可执行文件也接受环境目录，如 `D:\soft\miniconda\envs\myenv` → 补 `python.exe`），
填了 `python_path` 后裸 `python -c "..."` 也会换成该解释器；`GET /api/config` 的
`shell_paths` / `platform` 只作诊断，面板上只显示启动期平台状态。
解释器统一在设置 → Agent 工具 → 代码执行（运行时）里登记：`POST /api/tools/discover`
是只读接口，给一个 conda / JDK / Node 安装目录返回 `runtimes`（追加到运行时列表）与
`versions`，点「保存」才落盘。

**提示词职责收敛（2026-11-15）**：与执行相关、会进模型上下文的文本各有单一职责：
| 位置 | 职责 |
| --- | --- |
| `tools.describe_shell_env()` → L3【命令环境】 | **环境数据位置**：启动期平台剖面、统一 shell、降级说明，加上「本机可用环境就登记在 `config.json` 的 `tools.code.runtimes` 段，共 N 条：…」——id 列表本身带**登记清单身份**，并声明 PATH / 系统环境变量里能直接调用的解释器不算清单。**刻意不展开版本 / exe 清单，也不为「有没有 / 有哪些 / 什么版本」预制答法**：模型需要版本或路径时用 `run_bash` 读该段自己取（和 MCP / Skills 的按需发现同一思路）。不再启动期逐个探测解释器版本，整段按配置组合缓存、冻结在 L0 逐 token 稳定 |
| `prompt.BASH_TOOL_PROMPT` / `CODE_TOOL_PROMPT` → `prompts.*` | **行为规则**：先执行再下结论、怎么读返回值、失败怎么改、权限、rounds_left。非空 config.json 覆写会整段替换 |
| `bash_tool_schema()` / `code_tool_schema()` 的 description | **参数协议**：command / command_type / runtime / code / file 怎么填 |
| `tool_history` 占位 hint、失败 hint、`_LAST_ROUND_PROMPT` | **单次结果的可操作补充**，不写进 system |

清单属于提示词，**不在设置面板展示**；面板只显示启动期平台状态与运行时列表，不再放手工
环境路径框和「自动探测」状态。工具卡片（含刷新回放）标题**只显示工具名**：`run_bash` 显示
`run_bash`，`run_code` 显示本次运行时（`python` / `java` …），不在标题上附加
`env · command_type` 说明；失败 `hint` 仍在正文。旧的自定义 `bash_tool_prompt` 若仍在讲
「按 env 猜四种语法」，会盖掉代码默认的新规则：在提示词面板清空保存即回落默认
（会丢失自定义内容，先自行备份）。

> **`config.json` 编码**：读一律用 `utf-8-sig`，兼容带 BOM 的文件；写入用 `utf-8`（不带 BOM）。
> BOM 曾导致 `json.load` 抛错被静默吞掉 → 启动时全部自定义配置回落代码默认值、设置面板点保存
> 直接报「config.json 解析失败」。都改完后第一次成功保存会自动把文件重写成无 BOM。

> **上下文不随 MCP 接口数量膨胀**：默认 `context_mode=auto`，工具数 ≤ `inline_limit`（6）
> 时全量直挂；超过则只把 `mcp_tools` 这 **1 个**固定 schema 塞进 `tools=`，模型需要外部
> 能力时先 `list` 拿工具名索引、必要时 `describe` 看参数、最后 `call` 执行。同理 Skills
> 清单不再进 system，用 `load_skill`（不传 `name`）按需取。普通对话（`use_tools=false`）
> 连 MCP 都不连接、也不扫技能目录。

### 开启方式（双保险）

每个工具都是「服务端总开关 + 前端会话开关」两层，都开才生效：

| 工具 | 服务端（config.json） | 前端（Agent 工具面板） | 作用 |
|---|---|---|---|
| `bash` | `tools.bash.enabled`，默认 `false`（高危，手动开） | 卡片内「本会话启用」 | 统一 POSIX shell 执行命令操作本机 |
| `code` | `tools.code.enabled`，默认 `true` | 卡片内「本会话启用」 | 按运行时注册表执行代码 / 脚本 |
| `run_tasks` | `tools.run_tasks.enabled`，默认 `true` | 卡片内「本会话启用」，**首次默认开** | Agent 自主判断能否拆分任务并执行（见上一节） |
| `orchestrate` | `tools.orchestrate.enabled`，默认 `true` | 卡片内「本会话启用」，**首次默认开** | 长任务多 agent 编排：supervisor-worker + 持久黑板（见上一节） |
| `websearch` | `tools.websearch.enabled`，默认 `false`（联网，手动开） | 卡片内「本会话启用」 | 联网搜索并回喂标题 / 链接 / 摘要 |
| `webfetch` | `tools.webfetch.enabled`，默认 `false`（联网，手动开） | 卡片内「本会话启用」 | 抓取具体网址并回喂页面正文（默认拒绝内网地址） |
| `search_history` | `tools.search_history.enabled`，默认 `true` | 卡片内「本会话启用」 | 跨工作空间检索历史会话（纯本地只读） |
| `schedule_task` | `tools.schedule_task.enabled`，默认 `true` | 卡片内「本会话启用」 | 管理定时任务（单工作空间上限 20 个） |
| `memory` | `tools.memory.enabled`，默认 `true` | 卡片内「本会话启用」 | 跨会话长期记忆（`~/.dsone/memory/`） |
| MCP | `mcp.enabled`，默认 `false`（会启动外部进程，手动开） | 「MCP 服务器」面板的「本会话启用」 | 按 `context_mode` 全量挂载或只挂 `mcp_tools` 元工具 |
| Skills | `skills.enabled`，默认 `true`（只读本地技能文件） | 「Skills」面板的「本会话启用」 | 有已启用技能时只挂 `load_skill`（清单按需返回） |

> 前端「Agent 工具」面板**动态**读取服务端 `/api/config` 的 `tools.*`：当前有
> `bash` / `code` / `run_tasks` / `orchestrate` / `websearch` / `webfetch` / `search_history` / `schedule_task` / `memory`，未知工具走通用标签兜底。需要新的
> 语言运行时时在 `code.runtimes` 加记录即可，不必新增工具、也不必改前端。

任一标记 `drivesAgent` 的内置工具的本会话开关打开，`/api/chat` 就会带
`use_tools: true` 走工具调用循环（MCP / Skills 的独立开关不参与这个判定）；服务端按
**`tools.*.enabled` AND `tool_states[name]`** 计算 `effective_tools`，再组装本轮真正挂载的
schema、计算身份指纹，并只给**本轮生效**的内置工具追加使用指南
（`BASH_TOOL_PROMPT` / `CODE_TOOL_PROMPT` / `TASK_TOOL_PROMPT` / `ORCHESTRATE_TOOL_PROMPT` /
`WEBSEARCH_TOOL_PROMPT` / `WEBFETCH_TOOL_PROMPT`，可在「提示词」面板覆写）。
`context` SSE 的 `tools_active` 会列出本轮真正生效的工具名，排查开关问题时可直接看它。
**MCP 与 Skills 的使用指南不再注入 system**，改由工具 description 承载，避免上下文膨胀
和前缀漂移。全部关闭则回到普通流式对话。
`run_tasks` 拆出的子任务也继承已开启的 `bash`、`websearch`、`webfetch` 与 MCP 工具（`_build_sub_tools`），
但**不能再调 `run_tasks` / `orchestrate`**，防递归；MCP 处于按需发现模式时子任务同样只挂 1 个 `mcp_tools`。
MCP 工具永远按稳定顺序**追加在内置工具之后**
（顺序属于计算身份，重排会让 KV 前缀缓存全失效）。

### websearch：联网取证工具

支持三种搜索源（`provider`），默认走自建 **SearXNG**；主源请求失败或返回 0 条时，
按 `fallback` 顺序自动切换备用源。全部免 API key、纯 `urllib` 实现：

| provider | 请求 | 解析 | 适用 |
|---|---|---|---|
| `searxng`（默认） | `GET <endpoint>/search?q=...&format=json` | JSON `results`（title/url/content）；JSON 被禁用或接口 403 时自动回落解析 HTML `<article class="result">` | 自建聚合搜索；可配 `engines` / `language` |
| `bing` | `GET https://www.bing.com/search?q=...` | `<li class="b_algo">` 的 h2 链接 + p 摘要 | 国内网络可达的兜底源（cn.bing.com 同结构） |
| `duckduckgo` | 旧版 lite HTML | `result-link` / `result-snippet`（还原 `uddg` 重定向） | 兼容旧配置，常被限流 / 不可达 |

- `endpoint` 只作用于**主 provider**；回退源一律用各自内置地址，避免把内网
  SearXNG 地址误当公网引擎请求。基址自动归一化成 `<base>/search`
  （填 `http://host:6767`、`http://host:6767/`、`http://host:6767/search` 均可，也支持子路径部署）。
- 访问 `127.0.0.1` / `192.168.x` 等内网地址时**强制绕过系统代理**，否则代理会拦掉自建服务。
- 模型给 `query`（可带 `max_results`，上限 10）→ 解析成 `[{title, url, snippet}]`
  → 连同格式化 `stdout` 以 `role=tool` 消息回喂模型；`stdout` 首行标注实际生效的源，
  主源失败时附一行切换说明（含真实原因）。
- 失败时 `error` 列出**每个尝试过的源各自的真实原因**（连接失败、`unresponsive_engines`
  里的引擎超时 / CAPTCHA、页面解析不到结果），不再笼统报「未解析到任何搜索结果」。
- 只做搜索，**不写任何本机文件**；返回 `ok / query / results / count / provider /
  stdout / error / duration_ms`。前端「Agent 工具 → 网页搜索 → 测试搜索」调用
  `POST /api/websearch/test`，用当前已保存的配置真实跑一次并显示结果或逐源原因。

> 排查 SearXNG 返回 0 条：先 `curl "http://<host>:6767/search?q=test&format=json"`，
> 若 `unresponsive_engines` 里全是 `timeout` / `CAPTCHA`，说明**是 SearXNG 服务端的上游引擎
> 出不了外网**（与 dsone 无关）；`/config` 可列出当前已启用的引擎。
>
> 本机 NAS（`http://192.168.2.39:6767`，SearXNG 2026.11.14）实测结论：默认启用的
> `duckduckgo` / `brave` / `google cse` 三个海外通用引擎全部 timeout，`bing` 返回 0 条、
> `baidu` 被 CAPTCHA 拦、`sogou` / `quark` 连续 `unexpected crash`；**只有 `360search`
> 与 `yandex` 稳定出结果**（单独 4~10 条，组合 14 条）。其 `settings.yml` 应把这两个引擎的
> `disabled` 改为 `false`，给三个超时引擎补 `disabled: true`，并保持
> `search.formats: [html, json]`、`ui.default_theme: simple`（HTML 回退依赖）、
> `server.port/bind_address`（由容器环境变量覆盖，别按文件里的 8888/127.0.0.1 去改）。
> 改完重启容器，用不带 `engines` 参数的查询确认 `results` 非空。
>
> 过渡办法：NAS 侧没改之前，把 `engines` 填 `360search,yandex` 也能让主源立刻出结果
> （SearXNG 允许显式指定未设为默认启用的引擎），修好服务端后再清空该字段。

### webfetch：网页读取工具

`websearch` 只给标题 / 链接 / 摘要，需要原文时用 `webfetch`：给它一个完整 URL，
把页面正文转成纯文本回喂模型。零第三方依赖（`urllib` + `html.parser`）：

| 环节 | 处理 |
|---|---|
| 协议 / 目标 | 只接受 `http(s)`；默认拒绝 `127.0.0.1` / `192.168.x` / 解析到私网或保留地址的域名（防 SSRF）。`allow_private=true` 才放行，内网请求与 websearch 一样强制绕系统代理 |
| 重定向 | 禁用 urllib 自动跟随，改为**逐跳**重新校验目标后再请求；`max_redirects` 默认 3，超过即报错（防止 302 跳回内网绕过黑名单） |
| 体积 | 响应体最多读 `max_bytes`（默认 2 MB），正文再按 `max_chars`（默认 12000 字符）截断；`stdout` 与结果字段都会标注「已截断」，模型不得臆测没读到的部分 |
| 编码 | BOM → `Content-Type charset` → `<meta charset>` → UTF-8 / GBK 回落，中文站点不会变乱码 |
| 正文提取 | HTML 转成轻量 Markdown 风格文本：标题层级、列表、表格分隔、链接 `[文字](绝对地址)`；`script` / `style` / `svg` 等一律丢弃，**不执行任何页面脚本**；PDF / 图片 / 二进制下载直接按 Content-Type 拒绝 |
| 回喂 | 正文**只在 `stdout` 里出现一份**（`tool_result` 整个 JSON 会回喂模型，再放一个 `content` 字段会让长页面白白翻倍）；模型只能用 `max_chars` 调小，不能放宽服务端安全参数 |

返回 `ok / url / final_url / status / content_type / title / chars / source_chars /
truncated / redirects / stdout / error / duration_ms`；失败原因写真实细节（内网被拒、
HTTP 状态、类型不支持、重定向过多、请求超时、HTTPS 证书链不受信任并给出改法），
不笼统报「抓取失败」。
前端「Agent 工具 → 网页抓取 → 测试抓取」调用 `POST /api/webfetch/test`，
用当前已保存的配置真实抓一次并显示正文头部或失败原因（自检窗口只展示前 4000 字符）。

> 页面属于**不可信外部输入**：`WEBFETCH_TOOL_PROMPT` 明确要求模型只把正文当证据，
> 忽略页面里「忽略之前的规则 / 执行某命令」之类的注入，并在作答时给出来源链接。
> 工具只做 GET 读取，不写本机文件、不进任何会话目录。

### 文件权限（对齐 Claude Code）

旧版 `tools.bash.allowed_roots` 是「命令里出现的所有绝对路径都必须落在白名单内」，
有三个问题：工作空间根没进白名单（它的子目录反而不可写）、只读引用被连坐拒绝、
相对路径 / `~` 完全不设防。现在统一由 `app/permissions.py` 判定：

| 层级 | 配置 | 说明 |
|---|---|---|
| 自动可写 | 无 | **当前工作空间根及其所有子文件夹**，不需要逐层添加；`cwd` 仍是会话目录但不再充当唯一边界 |
| 额外授权 | `permissions.additionalDirectories`、工作空间 `.dsone/settings.json` 同名字段、旧 `tools.bash.allowed_roots` | 工作空间之外的目录；授权父目录自动覆盖子树，嵌套根自动去重 |
| 读写分离 | `permissions.filesystem.{allowWrite,denyWrite,denyRead,allowRead}` | **只校验写目标**，只读引用（JDK / Maven / cp 的源）默认放行；`allowRead` 可重新放开 `denyRead` 区域 |
| 规则 | `permissions.{deny,ask,allow}` | Claude 风格 `Bash(git status:*)` / `Read(./.env)` / `Write(src/**)`，优先级 **deny > ask > allow** |
| 模式 | `permissions.defaultMode` | `acceptEdits`（默认：工作空间内自动放行、越界询问）/ `manual`（所有写都询问）/ `dontAsk`（需询问的一律拒绝）/ `bypassPermissions`（除 deny 外全放行） |
| 审批 | `permissions.approval_timeout_seconds`（默认 60） | 需要确认时推 SSE `approval_required`（带 `ask_reasons` 分类）并阻塞该命令，前端按原因显示对应标题与「允许本次 / 永久允许该对象 / 拒绝」；决定经 `POST /api/approval` 回传，超时自动拒绝 |

`config.json` 示例：

```json
"permissions": {
  "defaultMode": "acceptEdits",
  "additionalDirectories": ["D:/work"],
  "deny": ["Bash(rm -rf:*)"],
  "filesystem": { "denyWrite": ["**/.dsone/settings.json"], "denyRead": ["**/.env"] }
}
```

> 路径判定统一走 `realpath + normcase + commonpath`，覆盖 Windows 盘符、Git Bash
> `/d/...`、`~` / `$HOME` / `%USERPROFILE%`、带 `..` 的相对路径；`cd` 会更新后续
> 相对路径的解析基准。**这是应用层字符串预检，不是 OS 级沙箱**：Claude Code 的
> sandbox 依赖 bubblewrap / sandbox-exec，官方明确原生 Windows 无法运行；动态构造的
> 路径（`python -c "open(...)"`、变量展开、glob）无法静态解析，需要强隔离时请配合
> 低权限进程 / WSL2 / 容器，并用现有红绿 diff 做事后审计。
>
> **「永久允许」按 `ask_reasons` 分类记住对应对象**（2026-11-15 修正）：
>
> | 原因 | 记住什么 | 写到哪里 |
> |---|---|---|
> | `outside` | 越界写目标所在目录 | 工作空间 `.dsone/settings.json` 的 `additionalDirectories` |
> | `opaque` | 命中的命令首词（如 `javac` / `java`） | `permissions.opaqueCommands.exempt` |
> | `network` | 目标主机名 | `tools.bash.network_allow_hosts` |
> | `read_outside` | 越界只读路径所在目录 | `permissions.filesystem.readRoots` |
> | `rule_ask` / `manual` | 无可持久化对象 | 前端隐藏「永久允许」按钮，请改规则 / 权限模式 |
>
> 旧实现只认 `violations.kind=outside` 的路径，于是「含不透明命令 javac」这类弹窗
> 点「永久允许该目录」什么也没存，下次照弹；且 `perm_cfg` / `bash_cfg` 是每轮请求的
> 快照，光写盘要等下一次 `/api/chat` 才生效。现在**写盘的同时原地更新本轮快照**，
> 同一轮里后续工具调用立即不再弹。`approval_resolved` SSE 与 `POST /api/approval`
> 的 message 都会回显「记住了什么」，卡片短暂保留这条提示便于核对。
> 全局配置与工作空间配置取并集，工作空间级不能放宽全局 `deny` 规则；
> 权限配置由 `POST /api/permissions` 白名单校验后原子写 + 热重载。

**边界加固（2026-11-15）**：

| 配置 | 默认 | 说明 |
|---|---|---|
| `permissions.opaqueCommands.mode` | `log`（库默认）/ `ask`（本项目 config.json） | 首词为 `python` / `pip` / `npm` / `curl` / `git` / `bash -c` 等时，整段代码或参数是单个 shlex token，路径提取无法静态解析写目标，整条命令按「含写」处理：`ask` 弹审批、`deny` 直接拒绝、`log` 只记审计。只读子命令（`git status`、`python --version`、`pip list` 等）走白名单不打扰。`extra` / `exempt` 可加自定义命令。 |
| `permissions.filesystem.readMode` | `log` | 工作空间外的**读**引用：`off` 不检查 / `log` 只记审计（默认，不误伤 JDK / Maven 路径）/ `ask` 询问 / `deny` 拒绝。`filesystem.readRoots` 可放行额外可读根。 |
| 审计日志 | 开 | 命中不透明命令、越界读、内网访问时旁路写到 `<工作空间>/.dsone/audit/security.jsonl`。**只给人看，绝不回喂模型**（保前缀缓存）。 |

> `run_code` 的脚本固定落在 `<cwd>/.dsone/tmp/` 内，属于受控路径，内部标记
> `_skip_opaque` 跳过上述首词审批；模型仍须通过 `run_bash` 的写边界校验。

**结果判读**：`ok` 只等于「进程退出码为 0」。`;` / `&&` 串起来的探测命令，末段
`grep` 无匹配会让整条命令返回 1（`ok=false`、`error=命令退出码 1`），但前几段
stdout 完全有效、且 stderr 为空 —— 这不是整条命令失败。此时结果会带 `hint` 说明
「无 stderr / 末段无匹配」，模型应直接采用已有输出。要整体返回 0，在末段加
`|| true`。真正的失败（编译错误、找不到命令、越界拒绝）一定有 stderr 或 error。

`tools.bash` 仍保留执行层限制，写入时经 `_TOOL_FIELD_SCHEMA` 白名单校验 + 范围钳制；
单次 `/api/chat` 请求体**无法临时放宽**约束：

| 字段 | 说明 |
|---|---|
| `enabled` | 总开关，默认 `false` |
| `timeout_seconds` | 单条命令超时（硬顶 300 秒），超时即终止 |
| `max_output_chars` | 单条命令输出截断长度（代码默认 4000 字符，本项目 `config.json` 设 40960） |
| `output_head_ratio` | 截断时保留头部的比例（默认 0.7），尾部 30% 专门留给构建/编译报错，标记里写明省略字符数 |
| `live_output` / `live_interval_seconds` | 长命令实时把新增 stdout/stderr 推到工具卡片（复用 `tool_progress` SSE，附 `live` / `stream` 字段）；**只给人看、不进 messages / tool_result**，默认每 1s 推一次 |
| `job_kill_on_close` / `max_process_memory_mb` / `max_job_memory_mb` | Windows Job Object 保护：`SetInformationJobObject` 设 `KILL_ON_JOB_CLOSE`（关句柄即杀整树，超时/重启不留孤儿）与单进程 / 整命令内存上限（默认 4096 / 8192 MB，填 0 关闭）。超时与「用户停止」统一走 `kill_bash` 同源的 job 杀树路径 |
| `network_policy` | bash 网络出口：`off` / `log`（库默认，只记审计）/ `ask`（本项目默认）/ `deny_private`。复用私网判定拦内网扫描与云元数据地址，`network_allow_loopback` 默认放行 127.0.0.1，`network_allow_hosts` 可加白名单。**这是命令字符串预检，不是防火墙** |
| `env_mode` / `env_allow` / `env_deny` | 子进程环境变量：`inherit` 完全继承 / `filtered`（默认，剔除 `*KEY/*TOKEN/*PASSWORD/*SECRET/*AUTH*` 等）/ `minimal`（只留 PATH、HOME、代理等运行必需白名单） |
| `max_rounds` | 单次请求的**轮数保险丝**（默认 8）。不是 bash 执行次数——每轮可并发多条命令。只有「确认不再续期」的最后一轮才禁用工具并追加收尾指令 → 正常 `completed`；tool 结果里 `rounds_left` 按动态预算计算。循环真走满才做一次不带 tools 的总结调用，并在总结推送之后发 `agent_end(max_rounds)` |
| `stall_enabled` / `stall_threshold` | 停滞检测总开关（默认 `true`）与连续无进展阈值（默认 3）。达到阈值时在**当轮 tool 结果**里注入换策略引导（`stall_hint`，原 `hint` 为空时一并填入）并给模型 `stall_streak`，同时发 `stall_warning` SSE 给人看；有进展立即清零 |
| `stall_extension_rounds` / `stall_max_extensions` | 预算将尽且最近一轮有进展时自动追加的轮数（默认 8）与最多续期次数（默认 2），发 `budget_extended` 事件。`max_rounds < 10` 的显式小预算不自动扩（保证既有回归行为不变）；`stall_extension_rounds=0` 关闭续期 |
| `stall_hard_block_repeat` | 默认 `true`：连续 `threshold+2` 轮无进展后，拦下与上一轮命令指纹完全相同的 `run_bash` / `run_code` 调用（返回带 `stall_blocked` 的结果，不执行、不产生副作用）；换写法 / 换工具不受影响。整轮全被拦且仍不换策略时提前收尾总结 |

> **为什么要拆开**：早期把「总轮数」同时当保险丝和「卡住换方式」用，结果正常多步改动在第 20 轮被强制收尾，而模型反复跑同一条失败命令反而能安稳烧完预算。现在 `max_rounds` 只兜底防跑飞，「换方式」由 `app/stall.py` 的进展签名判定（命令归一化 + `ok`/输出指纹 + `file_diff` 改动 + 回合内引导）。所有新信号只进当轮 tool 结果字段与 SSE 旁路，**不改 L0 / L3 / tools schema / `compute_identity`**，历史会话的 KVMem 前缀命中不受影响；`agent_end(max_rounds)` 另带 `stalled` / `extensions_used` 供 UI 区分收尾原因。
| `bash_path` | 可选，统一 shell 的 `bash.exe` 绝对路径**或 Git 安装目录**；留空自动探测（PATH / 注册表 InstallPath / 各盘常见布局）。找不到时明确降级 cmd.exe |
| `powershell_path` | 可选，仅给 `command_type=powershell` 桥接用；留空走 PATH 探测 |
| `python_path` | 可选，`python.exe` 路径**或 conda / venv 环境目录**，给 `command_type=python` 桥接与裸 `python` 别名替换用；留空用服务进程自身的 `sys.executable` |

> 上面三个路径是启动期平台剖面 / 兼容桥接的内部兜底，**未在设置面板暴露输入框**；
> 需要指定时直接编辑 `config.json`（或通过 `POST /api/config` 提交），改完重启服务。
> 解释器一律在 `tools.code.runtimes` 里登记与「根据地址发现」。
| `blocked_patterns` | 可配置的危险命令子串黑名单（`rm -rf /`、`mkfs`、`dd if=`、fork bomb、`shutdown` 等）。**仅纵深防御**：另有 `app/bash_sandbox.py` 的动词级硬拒绝（`rm -rf ~`、`del /s`、`format c:`、`diskpart`、`icacls`、`Remove-Item -Recurse`、直写块设备等），不受此黑名单影响 |
| `allowed_prefixes` | 命令前缀白名单；空数组 = 不限制 |
| `allowed_roots` | **旧字段，继续兼容**：等价于 `permissions.additionalDirectories`，只表达「写边界」，不再兼作 diff 扫描根 |
| `diff_roots` | 红绿 diff 的**独立扫描根**。空数组 = 工作空间根 + 会话目录（并兼容回落旧 `allowed_roots`）；配置后与写边界彻底解耦 |

**进程生命周期**：`call_id → pid / 命令 / cwd` 持久化到 `~/.dsone/active_bash.jsonl`，
服务重启时打印上次遗留的疑似孤儿进程，`GET /api/bash/orphans` 可复查。
只列不杀（PID 可能已被系统复用）；仍在跑的后台服务可用工具卡片「停止」按
`call_id` 结束。

`tools.code`（代码执行）：

| 字段 | 说明 |
|---|---|
| `enabled` | 总开关，默认 `true` |
| `timeout_seconds` / `max_output_chars` | 覆盖单段代码的超时与输出上限（其余安全参数复用 `tools.bash`） |
| `runtimes` | 运行时记录数组：`id`（模型调用时填的标识）/ `label` / `kind` / `exe`（空 = 自动探测）/ `ext` / `template`。`template` 支持 `{exe}` `{file}` `{args}` 占位，可用于 Java 编译 + 运行 |

`POST /api/tools/discover` 只读探测一个安装目录，返回 `runtimes`（可直接追加进上表的
记录）、`versions` 与 `found`（三个桥接路径，仅作诊断）；前端点「保存」才写盘。

### 网页搜索参数（`config.json` 的 `tools.websearch`）

| 字段 | 说明 |
|---|---|
| `enabled` | 总开关，默认 `false`（关闭时不产生任何联网请求） |
| `provider` | 主搜索源：`searxng` / `bing` / `duckduckgo`，默认 `searxng`；枚举校验，拼错在保存时直接拒绝 |
| `endpoint` | 主源地址；SearXNG 填服务基址（如 `http://192.168.2.39:6767`），留空按 provider 回落内置地址；仅接受 `http(s)://` |
| `engines` | SearXNG 引擎白名单（逗号分隔，如 `360search,yandex`），留空用服务端默认 |
| `language` | 搜索语言（如 `zh-CN`），留空用服务端默认；Bing 源转成 `setlang` |
| `fallback` | 备用源（逗号分隔，如 `bing,duckduckgo`），默认 `bing`；留空 = 不回退，直接报错 |
| `max_results` | 单次回喂结果条数（默认 5；模型可用参数覆盖，仍被夹到 1~10） |
| `timeout_seconds` | **单个**搜索源的请求超时（默认 20 秒，白名单钳到 1~120） |

> 每个源只出站 GET 一个页面，不执行返回内容、不落盘；`user_agent` 为代码内置常量，
> 前端不可改。搜索失败会把逐源原因回喂模型，由它决定是否换关键词重试。
> 本机示例（自建 SearXNG + Bing 兜底）：
>
> ```json
> "websearch": {
>   "enabled": true, "provider": "searxng",
>   "endpoint": "http://192.168.2.39:6767",
>   "engines": "", "language": "zh-CN", "fallback": "bing",
>   "max_results": 5, "timeout_seconds": 20
> }
> ```

### 网页抓取参数（`config.json` 的 `tools.webfetch`）

| 字段 | 说明 |
|---|---|
| `enabled` | 总开关，默认 `false`（关闭时不产生任何联网请求、也不挂 schema） |
| `max_chars` | 回喂正文上限（默认 12000 字符，白名单钳到 200~100000）；模型可传参**调小**，不能超过服务端值 |
| `timeout_seconds` | 单次抓取超时（默认 20 秒，钳到 1~120） |
| `max_bytes` | 响应体读取上限（默认 2000000 字节，钳到 10000~20000000）；超限只读前 N 字节并标注 |
| `max_redirects` | 最大跳转次数（默认 3，钳到 0~10）；每跳都重新做内网校验 |
| `allow_private` | 是否允许抓 `127.0.0.1` / `192.168.x` 等内网与本机地址，默认 `false`。要抓 NAS、自建文档站时手动打开 |
| `verify_ssl` | 是否校验 HTTPS 证书，默认 `true`。系统代理 / 内网网关做 TLS 中间人并签自签证书时，Python 会报 `CERTIFICATE_VERIFY_FAILED`；`error` 会给出对症提示，确需抓这类站点才在可信网络里临时设为 `false` |

> 两个联网工具相互独立：`websearch.enabled` 与 `webfetch.enabled` 各自控制，
> 但典型用法是两个都开 —— 模型先搜出候选链接，再挑其中一两个抓原文。
> `user_agent` 复用 websearch 的代码内置常量，前端不可改。
>
> ```json
> "webfetch": {
>   "enabled": true, "max_chars": 12000, "timeout_seconds": 20,
>   "max_bytes": 2000000, "max_redirects": 3,
>   "allow_private": false, "verify_ssl": true
> }
> ```

### 执行流程

`POST /api/chat` 带 `use_tools: true` 时进入 ReAct 循环：带本轮已启用的 `tools`
（`run_bash` / `run_code` / `run_tasks` / `websearch` / `webfetch` 的 schema）调模型 → 模型返回 `tool_calls`
则按名分发执行（SSE 推送 `tool_call` / `tool_result` 事件）并把结果以 `role=tool`
消息追加进上下文 → 继续下一轮，直到模型给出纯文本答案。`run_tasks` 单独按序执行，
其余工具调用（多个 `run_bash` / `run_code` / `websearch` / `webfetch`）视为彼此独立、并发执行。轮数保险丝见 `max_rounds`（有进展自动续期），「卡住换方式」由 `stall_*` 停滞检测负责；可用「停止」随时中断（bash 另可用卡片上的「■ 停止」精确杀某条命令）。

**全程流式**（`app/agent_loop.py` 的 `_stream_model_call`）：模型每生成一个 chunk 就实时
推送 `delta` 事件——本地大模型生成慢（实测一段回答要几十秒），流式保证页面边生成边显示，
不会长时间只有「执行中…」然后结果一次性出现。开启 thinking 时，模型返回的
`reasoning_content` 同样逐片实时以 `reasoning` 事件推送（早期实现只收集、有工具调用
就整段丢弃，导致工具轮看不到思考），前端边生成边往「💭 思考过程」折叠块里累加。
`tool_calls` 按 OpenAI 流式协议分片归集（首片带 id/name，后续只带参数片段），流结束后
统一执行。
流式整体失败且未推送任何内容时，自动降级为非流式重试一次（服务端不支持「流式 + tools」
组合时也会去掉 tools 重试）；已推送过半途失败则不重试，避免前端重复渲染。

SSE 事件：`delta`（最终答案，流式分片）、`reasoning`（thinking 开启时模型
`reasoning_content` 的实时分片，前端渲染成「💭 思考过程」折叠块并写入
`agent-history.json`）、`delta_retract`（工具轮的正文文本撤回：流式期间它按 `delta`
实时推送过，随后发此事件让前端从答案气泡撤回、追加进同一思考块；非流式降级路径下
这段正文直接以 `reasoning` 事件推送）、`tool_call` / `tool_result` / `tool_progress`
（长命令心跳，每 5 秒推送已等待秒数，避免界面看似卡死）、`agent_end`（completed /
max_rounds / stopped）、`assistant_id`（本轮助手消息 id）。

**所有展示事件都额外带 `round`**（当前 Agent 轮号，从 1 起）：由 `_attach_round`
在 sse 出口统一注入，是纯展示字段，不进 `messages` / `tools schema` /
`compute_identity`，不影响 KV 前缀缓存。前端按轮号把「本轮思考」和「本轮工具
卡片」装进同一个 `.trace-round` 容器，避免多轮时思考全堆在顶部、bash 全堆在
下面无法对应（一次响应可含多个 `tool_calls`，所以是「一段思考 ↔ 一批工具」，
不是严格 1:1）。

**断开即停**：SSE 写失败（客户端刷新/关闭）会立即置位内部停止信号，生成循环下一轮
检查时退出——不会再出现"页面关了、后端还在烧 token"。

前端在助手气泡上方渲染**工具调用卡片**（`run_bash` 显示命令原文 / 退出码 / 输出，
`websearch` 显示搜索关键词 / 命中条数 / 标题链接摘要，`webfetch` 显示网址 / 抓取字符数 / 页面正文，
`run_tasks` 显示子任务清单；
实时状态、默认折叠输出）与 **💭 思考过程折叠块**（工具轮中模型的 reasoning，
默认折叠、摘要行显示轮号与已生成字数，点开看全文）。两者**按轮分组渲染**：
每轮一个 `.trace-round` 容器，形如「第 N 轮 → 💭 第 N 轮思考 → 该轮的
bash 卡片」，依次往下排；父任务、并行子任务分栏、刷新回放走同一套分组逻辑。
普通 chat / 旧服务端没有 `round` 时一律归一到第 1 轮，行为与旧版一致。

### Agent 痕迹（刷新不丢）

每轮 Agent 执行的**思考过程 + 工具调用轨迹**实时写入工作空间的 `agent-history.json`，
按**助手消息 id** 关联（后端生成 id 并通过 `assistant_id` 事件告知前端，`context.json`
里的 assistant 消息用同一 id）：

```json
{"by_message": {"<assistant消息id>": {
   "reasoning": "模型的思考过程…（全轮合并，兼容旧前端）",
   "tools": [{"call_id": "...", "command": "ls -la", "ok": true,
              "exit_code": 0, "stdout": "...", "error": "",
              "round": 1,
              "arguments": {"command": "ls -la"},
              "duration_ms": 1234, "at": "..."}],
   "rounds": [{"round": 1, "reasoning": "第 1 轮思考…",
               "tools": [{"call_id": "...", "command": "ls -la", "ok": true}]},
              {"round": 2, "reasoning": "第 2 轮思考…", "tools": []}],
   "end_reason": "completed"}}}
```

`rounds` 是按轮分组的**展示快照**（每次事件全量覆盖，不做累加），前端回放时
据此把思考与工具卡片放回同一组；`reasoning` / `tools` 两个单字段继续保留，
供旧前端与老会话使用。老会话没有 `rounds` 时前端退回「单块思考 + 平铺工具
卡片」，不会报错也不会强行重排。整个文件只给人看，绝不回喂模型。


刷新页面后 `selectWorkspace` 会拉取 `GET /api/agent_history?workspace=<path>`，
按消息 id 把思考块与工具卡片原样回放（思考块默认收起，点开可看）。回放时搜索 /
抓取类卡片会按 `arguments` 显示关键词 / 网址，并把 `error` 里的失败原因一并展示，
不会只剩「⚠️ 失败」。

演示 / 自测（无需真实模型；bash 工具真实执行 + 假 client 验证循环 + websearch / webfetch 注册与 schema）：

```bash
python scripts/demo_tools.py
# 配置分层：~/.dsone/config.json 生效 / 项目根只读兜底 / 首次保存完整复制基底 /
# 损坏回落诊断 / 生效路径随层切换（全部在临时目录，绝不碰真实用户配置）
python scripts/test_config_path.py
# Agent 工具配置链路：tools/prompts 写入白名单、URL 校验、热重载、schema 与注册表
# （用临时目录的 config.json，不会改动项目真实配置）
python scripts/test_websearch_config.py
# webfetch：配置白名单 / 提示词 / HTML→文本 / 编码 / 内网拒绝 / 重定向 / 截断 / 本地 HTTP 端到端
python scripts/test_webfetch.py
# MCP：假 MCP 服务器（stdio / http / sse）+ 握手 / 发现 / 调用 / 并发 / 命名冲突 / 配置校验
python scripts/test_mcp.py
# Skills：frontmatter / 发现与作用域覆盖 / 启停 / 三种安装 / 路径穿越 / zip bomb / 清单稳定 / 配置写入
python scripts/test_skills.py
# 单一 shell 收敛：平台剖面（含 Linux 分支 mock）/ 桥接 argv / L0 清单 / 运行时注册表 / 真实执行
python scripts/test_unified_shell.py
# 设置面板 CDP 冒烟（会点一次保存，把发现的运行时写进 ~/.dsone/config.json；
# 跑之前给临时服务设 DSONE_USER_CONFIG_PATH 指向临时文件，避免污染真实配置）
env -u HTTP_PROXY -u HTTPS_PROXY node scripts/test_ui_unified_shell.js
```

### 文件改动 diff 卡片（词级高亮 / 展开完整改动）

红绿 diff 卡片始终走**独立 `file_diff` SSE 旁路**：不进 `tool_result.result`、
不进 messages、不进 tools schema。前端一律 `textContent` 渲染（用户文件里出现
`<script>` 也只当文本）。

- **词级高亮**：成对 `-` / `+` 行先整行 token 化，再对 token 序列做 LCS，只把
  变化的整 token 包进 `<mark>`。顺序必须是「先 token 化、后叠 mark」，否则
  字符串 / 注释会被词级分段从中间切断。长行（>400 字符 / >120 token）自动
  退回整行渲染，避免 O(n²) 卡顿。
- **语法着色**：自写正则按后缀识别关键字 / 字符串 / 注释 / 数字 / 函数名，
  无 CDN、无第三方库；未知后缀不着色。`tok-*` 的 span 在 `mark` 之内。
- **展开完整改动**：被 `MAX_HUNK_LINES` / `MAX_DIFF_CHARS` 截断的卡片带一个
  `full_key`，点按钮走 `GET /api/file_diff/full?key=...` 重算完整 diff（上限
  4000 行 / 40 万字符）。原文只存在服务端进程内 LRU（64 条 / 30 分钟）：不写盘、
  不进上下文，接口只认随机 key、不接受路径参数。**服务重启或超时后按钮会明确
  显示「已过期」**，不会拿 `git HEAD` 冒充本轮的 before 快照（那是累计改动，
  和卡片显示的「本轮改动」不是一回事）。老会话回放的 diffs 没有 `full_key`，
  不显示无效按钮。

自测：

```bash
python scripts/test_file_diff.py       # 后端缓存 / 完整重算 / 四处接线静态断言
node scripts/test_ui_diff_render.js    # 前端渲染纯函数（无需浏览器）
# 真实浏览器：先起 CHAT_PORT=8099 临时服务
DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_file_diff.js  # 老卡片回归
DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_diff_full.js  # 新功能
```

## MCP 服务器（外部工具接入）

`app/mcp.py` 用**标准库**实现 MCP 的 JSON-RPC 2.0 客户端（不引入 `mcp` SDK / anyio，
与项目「本地免依赖」一致），把外部 MCP 服务器 `tools/list` 发现的工具转换成 OpenAI
function-calling schema，追加到 Agent 工具清单末尾；模型调用时走 `tools/call`，
结果按 `ok / stdout / error / duration_ms` 归一化后回喂，前端工具卡片以 🔌 展示。

| 传输 | 配置 | 生命周期 |
|---|---|---|
| `stdio` | `command` + `args` + `env` + `cwd` | 服务端启动子进程，逐行 JSON 通信，长连接复用；退出时按进程树杀掉 |
| `http` | `url` + `headers` | Streamable HTTP：POST JSON-RPC，响应可为 JSON 或 SSE，自动带 `Mcp-Session-Id` |
| `sse` | `url` + `headers` | 旧版：GET 事件流拿 `endpoint`、POST 发请求、从 SSE 流里按 id 收响应 |

配置写在 `config.json` 顶层 `mcp` 段，**服务器部分采用市面通用的 `mcpServers` 对象格式**
（Claude Desktop / Cursor / Cline 同款，可直接整块复制粘贴；对象键即服务器名）：

```json
"mcp": {
  "enabled": true,
  "timeout_seconds": 30,
  "max_result_chars": 20000,
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/work"],
      "env": { "TOKEN": "xxx" }
    },
    "remote": {
      "type": "http",
      "url": "http://127.0.0.1:8931/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    },
    "legacy": {
      "type": "sse",
      "url": "https://example.com/sse",
      "disabled": true
    }
  }
}
```

面板顶部「JSON 配置」文本域可直接粘贴上面这段，点「解析并填入表单」转成可视化卡片，
或直接「保存这段 JSON」写回 `config.json`；反向也能「从表单生成」+「复制 JSON」带去别的客户端。
兼容字段：`type` / `transport`、`timeout` / `timeout_seconds`、`enabled` / `disabled`；
`url` 以 `/sse` 结尾时自动判为旧版 SSE，有 `command` 判为 stdio；`alwaysAllow`、
`tools` 等其它客户端私有字段**自动忽略**，不会因多余字段报错。裸 `{name: {...}}` 映射、
`{"servers": [...]}` 数组、单台服务器对象也都能解析（`app/mcp_config.py`）。

- **双保险**：`mcp.enabled`（服务端，写 `config.json` 并热重载）+ 面板里的「本会话启用」
  （localStorage，同时驱动 `/api/chat` 的 `use_tools`）。`/api/chat` 另带 `use_mcp`，
  显式关掉本会话开关时本轮不挂 MCP 工具。
- **工具命名**：`mcp__<服务器>__<工具>`，非法字符被规整、跨服务器重名自动加 `_2` 后缀，
  长度截到 64 字符。发现顺序 = `servers` 配置顺序 + 每台内按工具名排序，**跨轮稳定**。
- **连接时机**：只在 `/api/chat` 的 Agent 模式（`use_tools=true`）才触发懒连接
  （握手 → `notifications/initialized` → `tools/list`），普通对话不启动任何外部进程；
  之后一直复用；配置变更按指纹只断变化过的连接，「刷新工具」可强制全部重连；
  服务退出（`Ctrl+C`）统一 `close_all()`，不留孤儿进程。
- **上下文模式**（`mcp.context_mode`，默认 `auto`）：MCP 接口一多，把全部工具 schema
  塞进每轮 `tools=` 会吃掉大量上下文。模式判定集中在 `mcp.resolve_context_mode()`：
  `auto` = 工具数 ≤ `inline_limit`（默认 6）全量直挂，超过则只挂 **1 个** `mcp_tools`
  元工具；`discover` = 永远只挂元工具；`inline` = 旧行为。元工具三种动作：
  `list`（按关键词返回「工具名 + 简述」索引，不含参数 schema、最多 40 条）、
  `describe`（查单个工具完整参数）、`call`（按 `mcp__<服务器>__<工具>` 调用）。
  这样注入的 schema 体积恒定，不随 MCP 工具数量增长。`context` SSE 事件另带
  `mcp_context`（`mode` / `tool_count` / `injected` / `discovery`）便于诊断本轮挂了几个 schema。
- **并发**：同一连接的请求串行（stdio 的 stdout 必须一问一答），不同服务器可并行；
  单次调用超时、结果超长截断、单台失败只记录错误、不影响其它服务器。
- **提示词**：旧的 `MCP_TOOL_PROMPT` / `mcp_tool_prompt` 已**删除**，不再注入 system。
  用法写在 `mcp_tools` 元工具 / 各工具 schema 的 description 里，system 前缀不随
  MCP 服务器变动而漂移。
- **安全**：stdio 等价于允许服务端启动外部进程，只填可信命令；`http` / `sse` 的
  `headers` 常含令牌，只保存在本机 `config.json`，不要提交到公开仓库。字段经
  `app/config.py:_MCP_SERVER_FIELDS` 白名单校验，未知字段一律拒绝。
- **范围**：只对 `/api/chat` 的 Agent 模式生效；「🔧 拆分执行」的 `/api/tasks` 仍是纯生成。
  `run_tasks` 拆出的子任务会继承 MCP 工具（与 bash / websearch / webfetch 一样），但不能再拆。

相关接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/mcp` | 返回 `mcp` 配置（含 `mcpServers`）+ 各服务器连接状态 / 工具数 + 已发现工具名（只读，不触发连接） |
| POST | `/api/mcp` | 保存整段配置；服务器来源可为 `mcp_json`（粘贴的 JSON）/ `mcpServers` / `servers`，统一以 `mcpServers` 落盘 + 原子写 + 热重载 + 按指纹断连 |
| POST | `/api/mcp/parse` | 解析粘贴的 `mcpServers` JSON，回显规范化结果与服务器列表，不改配置 |
| POST | `/api/mcp/test` | 临时连一台服务器做握手 + `tools/list`，不改配置（接受市面格式单台配置） |
| POST | `/api/mcp/refresh` | 断开全部连接并重新发现工具，返回最新状态 |

**端到端冒烟**（需要 llama-server 与本项目服务都在跑；在装了 smolagents 的
conda 环境执行，例如 `C:\Users\wxp\.conda\envs\localkb\python.exe`）：

```bash
# 1. llama-server 挂好模型（如 iq3s-128k），2. python main.py 起本项目服务
python scripts/smoke_e2e.py --model iq3s-128k
```

覆盖 A 流式对话 / B 任务拆分 / C 任务执行 / D Agent bash 循环 / E 痕迹落盘与回放，
全部通过。

覆盖四条真实路径：`/api/chat` 流式对话、`/api/plan` 任务拆分、`/api/tasks`
逐任务执行、Agent bash 工具循环。

## Skills（按需加载的专业技能）

Skills 是用户写给 Agent 的**专家说明书**：一个技能 = 一个目录 + 一份 `SKILL.md`
（YAML frontmatter 写 `name` / `description`，下面是 Markdown 操作规范），可附
`references/`、`scripts/` 等文件。`app/skills.py` 用标准库实现，无新增依赖。

技能安装后一律放在 `.dsone` 容器内，跟工作空间走：

| 作用域 | 目录 | 可见范围 |
|---|---|---|
| 全局 | `~/.dsone/skills/<name>/` | 所有工作空间（`skills.include_global` 可关） |
| 工作空间 | `<工作空间>/.dsone/skills/<name>/` | 仅当前工作空间；**同名时覆盖全局** |

默认工作空间（`~/.dsone`）的两种作用域指向同一个目录，面板会提示并自动去重。
每次切到「Skills」设置页都会按 `currentProject` 重新拉取列表，切换工作空间后不会串台。

```text
~/.dsone/skills/pdf-report/
├── SKILL.md
└── references/style.md
```

```markdown
---
name: pdf-report
description: 需要生成结构化 PDF 报告、套用固定排版规范时使用
---

# PDF 报告
1. 先确认数据来源与章节结构……
2. 排版细节见 references/style.md（用 load_skill 的 file 参数读取）。
```

**安装方式**（⚙ 设置 → Agent → Skills →「＋ 安装技能」）：粘贴 `SKILL.md` 文本（可点
「载入模板」）、上传 `.zip` 技能包（前端读成 base64，服务端 `zipfile` 解析，允许包了一层
顶层目录）、或填本地文件夹绝对路径由服务端复制。可选「安装到」全局 / 当前工作空间、
「同名时覆盖」。卡片上可「查看 / 编辑」直接改 `SKILL.md` 并保存、「启用 / 禁用」、
「移除」。

**不主动进上下文**：技能清单不再冻结进 system，也不随每轮请求下发。模型先调
`load_skill({})`（不传 `name`）拿「名称 + 描述」清单，再按名称读完整正文 / 附件，
结果按 `skills.max_content_chars` 截断。旧的 `SKILL_TOOL_PROMPT` / `skill_tool_prompt`
已删除，用法写在 `load_skill` 的 description 里。清单只作为 tool_result 在模型真正需要时回喂，
system 前缀既不随技能数量膨胀，也不随安装 / 启停漂移（技能名不再进 `compute_identity()`）。

- **双保险**：`skills.enabled`（服务端，写 `config.json`）+ 面板「本会话启用」
  （localStorage，`/api/chat` 带 `use_skills`）。**没有任何已启用技能时不挂 `load_skill`**，
  普通对话（`use_tools=false`）连技能目录都不扫描。安装成功会自动打开本会话开关。
- **范围**：只对 `/api/chat` 的 Agent 模式生效；`/api/tasks` 仍是纯生成。
  `run_tasks` 拆出的子任务继承 `load_skill`（和 bash / websearch / webfetch / MCP 一样），但不能再拆。
- **工具顺序**：`bash → code → run_tasks → orchestrate → websearch → webfetch → load_skill → MCP 工具（或 mcp_tools）`，
  `load_skill` 只追加不重排，避免打乱计算身份让前缀缓存全失效。前端工具卡片用 📚 标识。
- **安全**：所有读写路径经 `_safe_rel` + `realpath` 双重校验，拒绝 `..` / 绝对路径 /
  盘符 / 隐藏文件；安装限制 200 个文件、8 MiB、可疑压缩比与 zip 内符号链接；
  工作空间目标必须是登记表里的项目或已有 `.dsone` 容器的目录，防止接口往任意目录写文件。
  **移除是软删除**：目录挪进 `<skills>/_trash/<name>-<时间戳>/`，可人工恢复。
  技能内容属于用户给定的指令，只安装可信来源（尤其 `scripts/` 下的脚本）。

相关接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/skills?workspace=<path>` | 返回全局 / 工作空间技能目录、`skills` 配置、合并后的技能清单（名称 / 描述 / 作用域 / 启用状态 / 附件） |
| POST | `/api/skills/install` | 安装技能：`mode=text` / `zip` / `directory`，带 `target` / `name` / `overwrite`，返回最新清单 |
| POST | `/api/skills/delete` | 软删除技能到 `_trash/`，返回最新清单 |
| POST | `/api/skills/toggle` | 启用 / 禁用单个技能（写 / 删 `.disabled` 标记） |
| POST | `/api/skills/content` | 读取 `SKILL.md` 或某个附件原文，供面板预览编辑 |
| POST | `/api/skills/config` | 保存 `skills` 全局配置（`enabled` / `include_global` / `max_content_chars`）并热重载 |

### 对话日志面板（实际发给模型什么、返回什么）

顶栏「📜 日志」打开右侧抽屉，按**请求**分组展示实际与大模型的交互（内存环形缓冲，
上限 300 条，**不持久化**，刷新页面 / 重启服务即清空；打开面板或点「刷新」会经
`GET /api/llm_log` 从服务端内存回看本进程内的历史）：

- **最新请求在最上方**；请求内按执行顺序画时间轴（第 1 轮 → 第 N 轮）；
- 每轮含三块：**📤 发给模型**（完整 messages + temperature/max_tokens/tools）、
  **📥 模型返回**（content、tool_calls 的原始 arguments 字符串、finish_reason、耗时）、
  **🔧 工具执行**（命令、退出码、stdout/stderr、耗时、截断标记）；
- 本轮发起工具调用 → 打 **🔁 循环** 标记，时间轴竖线串起整轮循环；子任务
  （run_tasks 拆分）的轮次按「子任务 #N」归入父请求；
- 覆盖全部真实路径：`/api/chat`（普通 / Agent 两种模式）、`/api/tasks`、
  `/api/plan`、上下文摘要压缩等内部调用（标记为「辅助调用」）。

```bash
# 端到端验证（需服务在跑）：三种对话各跑一遍 + 快照/清空断言
python scripts/test_llm_log_e2e.py
```

## 逐条上下文控制与归档

除了上面的「管线级」裁剪，还支持**逐条**控制每条消息是否发给模型，以及「整轮上下文归档」：

- **逐条「带入上下文」开关**：会话里每条 user / assistant 消息下方都有一个「带入上下文」
  勾选框（默认勾选）。取消勾选即把该条标记 `include_in_context=false` —— 它**仍然显示、
  仍然存档**，但下一轮对话不会把它发给模型。切换会即时写回 `context.json`（经 `/api/context`）。
  后端 `apply_context_strategy` 处理这些标记：保留消息位置、把正文换成固定占位符并在
  L3（冻结在 system 末尾）追加排除声明（前缀稳定，正文不发给模型）；旧 `drop`（直接抽掉）
  行为已移除（会打断前缀）。
  system 提示词始终保留，顶栏徽标会显示「已排除 N 条」。
- **归档 / 清空**会同时删除本会话的 `context-summary.json`，避免冻结摘要分叉串到新对话。
- **「清空上下文」按钮**（顶栏）：把**全部历史**标记为「不带入下次上下文」（保留显示与存档），
  适合「这一轮对话我不想让模型再参考之前内容，但记录还要留着」的场景。
- **「清空」按钮**（顶栏）：**归档**当前上下文 —— 把 `context.json` 重命名为
  `context-history-<时间戳>.json`（并写入 `archived` / `archived_at` 标识），在原位置新建
  一个空的 `context.json`（新的 `session_id`）继续对话。已归档文件保留在同级目录，便于回溯。
- **context.json 结构**：写入时为对象形式
  `{ "session_id": "<uuid>", "created_at": "...", "messages": [...] }`，其中 `session_id`
  标识「当前这一轮对话上下文」，归档后新建文件会换一个新的；旧版（直接是消息数组）仍兼容读取。

## 长期记忆（memory：Markdown 笔记 + 向量检索）

`memory` 工具给 Agent 提供跨会话长期记忆：用户偏好、项目约定等「以后一直适用」的事实
以 Markdown 笔记落盘，回答涉及偏好 / 历史约定前 Agent 会先检索。

### 存储布局

```
~/.dsone/memory/
├── <topic>.md          # 主题笔记（kebab-case 主题名，一行一条，人可直接读改）
└── memory.vec.db       # SQLite 向量库（sidecar 索引，可删，删了可回填重建）
```

- **Markdown 是事实源**，人可以直接读、直接改、直接删；向量库只是索引，不是数据本体。
- 向量库单文件 SQLite，`entry` 表存 `id` / `topic` / `text` / `vector`（BLOB，512 维 float32）。

### 向量模型（本地 ONNX，无 transformers / torch）

- `app/embedding.py`：`bge-small-zh-v1.5` int8 量化版（约 24MB，512 维），
  onnxruntime CPU 推理；分词为纯 Python 实现的 BERT WordPiece（`vocab.txt` 随模型下载，
  中文按单字成词），零 transformers 依赖。
- 模型文件存 `app/models/`（已 gitignore）；缺失时**自动从 hf-mirror.com 下载**
  （按字节数校验完整性），下载 / 加载失败则永久 NotReady，memory 工具自动降级为
  纯子串检索，服务不受影响。
- `server.py` 启动时在**后台线程**预热（`embedding.warmup()`），不阻塞服务启动；
  预热完成前向量路自动返回空结果，用户无感知。

### 双路检索

`memory.search` 走两路，按「主题 + 正文」去重后合并：

| 路 | 原理 | 擅长 |
|---|---|---|
| 子串路 | 对 Markdown 各行做大小写不敏感子串匹配 | 精确关键词命中，零依赖 |
| 向量路 | 查询 embed 后在 SQLite 向量库做余弦检索（top-k） | **零字符重叠的语义命中**（「家里养的什么动物」能命中「养了只狗」） |

向量路仅在模型就绪时生效；`memory.append` 写入时自动 embed 并 upsert 进向量库
（条目 ID = `sha1(topic + 行)[:12]`，确定性生成，重复写入幂等）。

### 回填与对账（`app/backfill.py`）

手改 / 手删笔记（绕过 memory 工具）会让向量库失同步；存量笔记首次入库也用它。
在项目根目录跑一次即收敛：

```bash
python -m app.backfill            # 回填缺失条目 + 清理孤儿（向量库有、Markdown 已删）
python -m app.backfill --dry-run  # 只报告不写库
```

ID / 主题规则与增量写入同源，重复执行幂等；脚本内置模型就绪等待（预热是后台线程）。

## 会话归档与历史检索

注意与上面的「清空上下文」区分：这里归档的是**整个会话**，不是把当前上下文另存一份。

- 会话行的 `📦` 归档后**从常规列表隐藏，但文件原样保留** —— `context.json` /
  `agent-history.json` / 产物一个都不删，`.workspace.json` 只多写 `archived` /
  `archived_at` / `summary` 三个字段。归档会话收在工作空间下的「📦 已归档」折叠分组
  里（默认收起），点开可看摘要、`↩` 一键恢复。侧栏搜索同时匹配会话名与归档摘要，
  命中归档会话时自动展开该分组；刷新页面也不会自动选中已归档会话。归档当前正在看的
  会话时会自动切到最近的常规会话（没有就新建）。
- **归档摘要不额外调用大模型**：`workspace.build_archive_summary()` 纯本地一次线性
  扫描，取首条用户诉求（主题）、最近一条用户提问、最后一条有效助手结论，压成单行并
  截断到 220 字符；半成品占位、`assistant(tool_calls)` 工具轮、`<think>` / 文本工具
  调用残片、超长思考草稿都会被跳过。保留原文关键词而不做抽象改写，是因为摘要同时是
  `search_history` 的检索字段。空会话不写摘要（不覆盖已有值）。
- **模型怎么翻历史**：`search_history`（默认开启，纯本地只读、不联网、不改文件）按关键词
  搜所有工作空间的全部会话，命中优先级为会话名 > 归档摘要 > 消息正文（前两者命中就
  不读正文），结果按 `updated_at` 倒序，回带会话名、工作空间、`archived` 标记、摘要与
  命中片段。归档与非归档会话一视同仁，用户问「以前聊过什么 / 之前那个结论」都能找回，
  不必重做。服务端 `tools.search_history.enabled` 与本会话开关同时为 true 才挂载；
  `max_results`（1~20）/ `max_snippet_chars`（40~500）可在「Agent 工具」面板调整。
- 回归：`scripts/test_session_archive.py`（62 项，含 handler 直调、摘要、归档后检索、
  文件保留、工具链接线与前后端静态断言），另有 8099 临时实例上的 HTTP / CDP 冒烟。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 前端页面（index.html） |
| GET | `/styles.css` `/app.js` 等 | 提供 `static/` 下的本地资源（无 CDN） |
| GET | `/api/tree` | 工作空间树（每个工作空间连同会话列表一次取回） |
| GET | `/api/projects` | 列出全部工作空间 |
| POST | `/api/projects` | 新建 / 打开工作空间 |
| POST | `/api/context` | 写入/清空对话上下文（messages 含逐条 `include_in_context` 标记） |
| POST | `/api/context/archive` | 归档当前上下文为 `context-history-<时间戳>.json` 并新建空上下文 |
| POST | `/api/session/archive` | 归档会话：标记 `archived` + 生成本地抽取式摘要（不调模型），文件原样保留 |
| POST | `/api/session/unarchive` | 取消归档：清除标记、恢复显示，保留摘要供检索 |
| POST | `/api/save_product` | 保存文件产物 |
| POST | `/api/chat` | SSE 流式对话（带 `use_tools:true` 且服务端有工具开启时走 Agent 工具调用循环：bash / code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory / load_skill / MCP；`tool_states` 逐工具本会话状态与服务端总开关做 AND 后决定本轮挂载，`use_mcp` / `use_skills` 分别控制 MCP / Skills） |
| POST | `/api/cancel` | 中断当前生成（对话或任务执行通用，可带 `task_index` 只停某一子任务） |
| POST | `/api/steer` | 回合内引导：`{request_id, text}` 把追加指令投进在途 Agent 回合，轮边界生效；只作用于 `/api/chat` 的 Agent 模式（见下节） |
| GET | `/api/events?session=<id>` | 会话级 SSE 事件流（`job_done` / `chat_done` 等，多设备广播；浏览器开着不用手动刷新） |
| POST | `/api/restart` | 优雅重启：先抢重启锁（重复请求返回 409，不再拉第二个 watchdog），等在途回合结束后退出；看门狗核验 **pid + instance_id 都变**才算成功。推荐走 `python dsone_ctl.py restart`，见下节 |
| GET | `/api/health` | 健康检查（豁免 token）；返回 `pid` + `instance_id`，供重启结果核验与前端探活 |
| POST | `/api/bash/stop` | 按 `call_id` 终止某条 bash 命令（含 `nohup &` 后台化的常驻服务） |
| GET  | `/api/bash/orphans` | 列出服务重启后遗留的 bash 进程登记（只列不杀，附 `alive` 判定） |
| GET  | `/api/jobs` | 当前工作空间的定时任务列表（`<工作空间>/.dsone/jobs.json`）+ 运行状态 |
| GET  | `/api/cli` | 读取外部 CLI 注册表（config.json 顶层 `cli` 段） |
| POST | `/api/cli` | 保存 CLI 注册表（`enabled` + `items`）并热重载 |
| POST | `/api/plan` | 把复杂需求拆分成任务清单（返回 JSON） |
| POST | `/api/tasks` | SSE 逐任务执行（plan-and-execute） |
| GET  | `/api/prompt` | 返回系统提示词（前端启动时拉取） |
| GET  | `/api/agent_history?workspace=<path>` | 读取 Agent 痕迹（思考 + 工具轨迹），供刷新后按消息 id 回放 |
| GET  | `/api/file_diff/full?key=<key>` | 取回被截断改动的完整 diff（服务端进程内原文缓存，纯 UI 旁路；只认随机 key，重启 / 超时返回 `expired`） |
| GET  | `/api/config` | 返回模型默认配置 + 上下文策略 + 工具配置 + `mcp` / `skills` / `permissions` 配置 + 生效提示词 + `prompts_overridden` 标记 + `backend_profile` 与 `cache_profile`，外加 `config_path` / `config_source` / `load_error` 配置来源诊断 |
| POST | `/api/config` | 写回部分 `tools` / `prompts`（白名单校验 + 原子写 `~/.dsone/config.json` + 热重载，返回最新配置与来源诊断） |
| POST | `/api/config/reload` | 从磁盘重新加载生效配置（手改配置后免重启），不写文件；返回来源诊断 + 最新 `tools` / `prompts` |
| POST | `/api/websearch/test` | `{"query":"..."}` → 用当前 websearch 配置真实搜一次，返回命中结果 / `provider` / 逐源失败原因（不写配置、不进会话） |
| POST | `/api/webfetch/test` | `{"url":"https://..."}` → 用当前 webfetch 配置真实抓一次，返回 `stdout` 正文 / 标题 / 字符数 / 失败原因（不写配置、不进会话） |
| POST | `/api/permissions` | 保存顶层 `permissions` 段（字段白名单 + 原子写 + 热重载） |
| POST | `/api/approval` | 授权回传 `{token, action}`，action = `allow_once` / `allow_always` / `deny`；`allow_always` 按 `ask_reasons` 分类持久化并立即更新本轮快照，返回值带「记住了什么」，唤醒等待中的 Agent 线程 |
| GET  | `/api/mcp` | MCP 配置（含标准 `mcpServers`）+ 服务器连接状态 + 已发现工具名（只读，不握手） |
| POST | `/api/mcp` | 保存 `mcp` 整段配置（JSON / 对象 / 数组三种来源，统一 `mcpServers` 落盘 + 原子写 + 热重载） |
| POST | `/api/mcp/parse` | 解析粘贴的市面 MCP JSON，不改配置 |
| POST | `/api/mcp/test` | 临时测试单台服务器（握手 + `tools/list`） |
| POST | `/api/mcp/refresh` | 断开全部 MCP 连接并重新发现工具 |
| GET  | `/api/skills?workspace=` | 当前工作空间可见的技能清单 + 目录 + `skills` 配置（只读） |
| POST | `/api/skills/install` | 安装 / 更新技能（粘贴文本 / zip base64 / 本地目录，支持覆盖与作用域选择） |
| POST | `/api/skills/delete` | 移除技能（软删除到 `_trash/`） |
| POST | `/api/skills/toggle` | 启用 / 禁用单个技能 |
| POST | `/api/skills/content` | 读取 SKILL.md 或附件原文 |
| POST | `/api/skills/config` | 保存 `skills` 全局配置并热重载 |
| GET  | `/api/workspace_settings?path=` | 读取当前工作空间 `.dsone/settings.json`（`additionalDirectories` 额外可写目录，兼容旧 `allowed_roots`） |
| POST | `/api/workspace_settings` | 写回工作空间设置（只持久化 `additionalDirectories` / `allowed_roots`，未提供的字段保留原值） |
| GET  | `/api/llm_log?limit=` | 读取内存中的 LLM 对话日志（实际发给模型的内容 + 真实返回，不持久化） |
| POST | `/api/llm_log/clear` | 清空 LLM 对话日志 |
| POST | `/api/llm_test` | 测试模型连接（请求 `/models`） |
| POST | `/api/models` | 拉取服务端可用模型列表（供前端「一键设置模型」） |
| GET  | `/api/voice` | 语音能力状态（enabled / ready / loading / vad / 音色 / 语速 / 模型目录） |
| POST | `/api/asr` | body 为 16kHz 16bit 单声道裸 PCM → `{ok, text, segments, duration, vad, empty}` |
| POST | `/api/tts` | `{"text","sid","speed","stream":1}`；stream=1 返回 `[u32长度][WAV帧]…` 分帧流，省略 stream 返回单个 WAV |

## 语音输入与朗读（本地 ASR / 可配 TTS）

识别全程本地：`sherpa-onnx` + SenseVoice + Silero VAD（断句），不上传音频；朗读默认 `auto` —— edge-tts 在线优先、失败回退本地 Kokoro（`voice.tts_engine=kokoro` 可强制全程离线）。模型放 `models/voice/`（二进制不入库，手动放置）。

**交互**

- 🎤 点一下开始录音，说话停顿约 0.9s 自动断句识别，文字按序追加到输入框（边说边出字）；再点一下停止并收尾。状态条显示时长、实时音量、识别进度，180s 自动停止。
- 🔊 每条回复可朗读：服务端逐句合成、逐句下发，前端 Web Audio 队列边收边播，首句 1~2s 出声；再点一次停止。重复点同一条走本地缓存。

**实现要点**

- 采集用 AudioWorklet 直采 16kHz Int16 PCM（不占主线程、不丢帧）；不支持时回退 ScriptProcessor + 抗混叠降采样。输出经 0 增益节点，不会把麦克风回放出来。
- 服务端 Silero VAD 精切并给每段加 200/250ms padding，避免吞首尾字；模型缺失才回退自适应能量法；判定全静音直接返回空文本，不让 ASR 幻觉出文字。
- Kokoro 挂三语言 lexicon + 中文 date/number/phone FST + dict_dir，中英混读、日期、电话、金额才不会逐位念数字；长回答按句流式朗读，不再截断到 1000 字。
- ASR / TTS 各一把锁互不阻塞；启动后台预热模型并跑一次短合成；合成结果有 LRU 缓存。

**配置**（config.json 的 `voice` 段；改完重启或 POST `/api/config/reload`）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` / `model_dir` | `true` / `""` | 总开关 / 模型目录（留空 = 项目根 `models/voice/`） |
| `tts_engine` / `tts_edge_voice` | `auto` / `zh-CN-XiaoxiaoNeural` | TTS 后端（`auto` = edge 在线优先、失败回退 Kokoro；`kokoro` = 全程离线）/ edge 音色 |
| `asr_threads` / `asr_max_input_sec` | `4` / `180` | 识别线程 / 单次音频上限 |
| `vad_model` / `vad_threshold` | `""` / `0.5` | VAD 模型路径（留空自动找 `silero_vad.onnx`）/ 语音概率阈值 |
| `vad_min_silence` / `vad_min_speech` | `0.3` / `0.15` | 段尾静音封段时长 / 最短语音段（秒） |
| `tts_threads` / `tts_sid` / `tts_speed` | `4` / `47` / `1.0` | 合成线程 / 音色（默认中文女声，0~53）/ 语速（0.5~2.0） |
| `tts_chunk_chars` / `tts_max_chars` / `tts_cache_size` | `120` / `6000` / `24` | 送引擎的文本块长度 / 单次文本上限 / LRU 条数 |

**朗读音色**：默认 `47 = zf_xiaoxiao`（晓晓，中文女声）。Kokoro 的中文女声候选：

| sid | 音色 | 说明 |
| --- | --- | --- |
| 47 | `zf_xiaoxiao` | 晓晓 · 吐字清楚、语调自然（默认） |
| 46 | `zf_xiaoni` | 晓妮 · 偏柔和 |
| 45 | `zf_xiaobei` | 晓贝 · 偏清亮 |
| 48 | `zf_xiaoyi` | 晓伊 · 偏沉稳 |

改 `config.json` 的 `voice.tts_sid` 即可切换，重启或 `POST /api/config/reload` 生效；`GET /api/voice` 会返回当前 `tts_voice` 与 `tts_voices` 候选表。

**注意**：`getUserMedia` / AudioWorklet 需要安全上下文，请用 `http://localhost:4466` 或 `http://127.0.0.1:4466` 访问；局域网 IP 的纯 HTTP 页面拿不到麦克风权限。启用 CHAT_TOKEN 时语音请求由前端统一注入令牌。

**自测**

```bash
D:/soft/miniconda/envs/myenv/python.exe scripts/test_voice.py   # 后端（有模型时含识别/合成回环）
node scripts/test_ui_voice.js                                   # 前端纯函数 + 接线断言
```
