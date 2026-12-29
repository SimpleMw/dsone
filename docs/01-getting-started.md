# 快速上手与项目结构

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。
>
> 2026-11-28 更新：新增 `tests/`（测试分组清单 + 统一 runner）与 `docs/`（本分册）；脚本本体仍在 `scripts/`，下方目录树为拆分前的原样记录，最新速览见根 README。

## 本页章节

- 项目结构
- 安装
- 启动 Web 服务
- 命令行示例（可选）
- 前端布局（会话 / 配置分离）

---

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
│   ├── server.py         # HTTP 处理器（基础 helper + 路由薄委托 + run_job / run_server）
│   ├── api/              # 路由分发子包（2026-11-28 B1/B2）
│   │   ├── turn.py       # 在途回合子系统（回合注册表 / SSE / 上下文压缩事件）
│   │   └── routes_*.py   # 按域方法体：core / voice / history / config / workspace / chat / session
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
│   ├── tools.py          # 工具注册表 + 内置工具执行（run_bash / run_code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory）
│   ├── shell_env.py      # 平台 / Shell 探测与命令安全（B3 从 tools.py 抽出，62 个名字别名兼容）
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
│   ├── app-core.js       # 前端逻辑：token 门 + 全局状态 + 工具配置
│   ├── app-mcp.js        # MCP / Skills / CLI 注册表 / 提示词面板
│   ├── app-chat.js       # 对话流、Markdown 渲染、发送 / steering / SSE
│   ├── app-tools.js      # 工具调用卡片、diff、审批、推理盒
│   ├── app-workspace.js  # 工作空间树、会话管理、保存导出
│   ├── app-tasks.js      # 任务编排、日志面板、启动
│   └── app-voice.js      # 语音 ASR / TTS、定时任务面板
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

> **上帝文件治理（2026-11-28 续，B1–B3 已落地）**：
> B1 把 `server.py` 约 1000 行的 `_run_turn` 连同回合注册表、上下文压缩事件
> helper 抽到 `app/api/turn.py`；B2 把 `Handler` 的 61 个路由方法体按域拆到
> `app/api/routes_*.py`，`server.py` 只保留同名薄委托（3950 → 1010 行）；
> B3 把 `tools.py` 的平台 / Shell 探测与命令安全（约 1000 行）抽到
> `app/shell_env.py`（3469 → 2476 行）。三处都 re-export 全部旧名字，
> `from app.server import X` / `from app.tools import X` 继续可用；
> `routes` 在首次请求时才加载 `app.server` 取实例级常量，无循环导入。
> 静态接线断言改走 `scripts/server_sources.py` 的聚合源码视图，见 [08 自测](08-testing.md)。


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

前端为本地文件（均**无 CDN 依赖**）：`index.html`（结构）/ `styles.css`（样式）/ `app-*.js` 7 个经典脚本（逻辑，按序加载）。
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
