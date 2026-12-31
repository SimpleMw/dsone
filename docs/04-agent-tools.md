# Agent 与工具

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- 拆分成任务执行（plan-and-execute）
- Agent 自主拆分执行（run_tasks）
- 多 Agent 编排（orchestrate）
- Agent 工具（bash / code / run_tasks / orchestrate / websearch / webfetch / search_history / schedule_task / memory / load_skill / MCP）

---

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


## 多智能体协同群聊（swarm）

`orchestrate` 是「模型自主决定发起的一次性编排」；`swarm` 面向**用户主动发起、可长期存在的多智能体协同**：
使用者在「协同作战室」页面（`/swarm.html`）建群、发布需求，多个**具名智能体**在聊天群里协同，
以聊天群形式展现，成果沉淀在共享黑板。与 `run_tasks` / `orchestrate` 的本质区别：

- **智能体是全局注册的一等实体**，不是一次性 worker——可手动编排身份（名字 / 人设 / 模型 / 颜色），
  同一个智能体能被拉进多个群参与不同任务；
- **协调者（coordinator）模式**：每个群有一个协调者智能体，循环「读群聊 + 黑板 → 决策（派活 / 插话 / 收尾）」，
  成员智能体用真实工具集执行，结果写回黑板；
- **聊天群展现**：消息按波次分组、@提及可视化、成员状态点（忙 / 闲 / 等待 / 出错）实时亮灭。

### 数据模型

```
agents（全局注册表，~/.dsone/agents/）
├── id、name、persona（人设提示词）、model_id、color
└── 可被多个群引用

groups（群，每群一个文件夹 ~/.dsone/swarm/groups/<gid>/）
├── members：引用 agent id + 群内附加指令（可选）
├── coordinator：协调者 agent id
├── goal：群任务需求
├── file_isolation：文件隔离开关（群级）
└── messages：群消息流（落盘，刷新可回放）
```

### 关键机制（复用 orchestrate 的轮子）

- **黑板**：直接复用 `orchestrator.Blackboard`（文件锁 + 原子写 + 延迟投递全套），落盘
  `~/.dsone/orchestration/swarm-<gid>.json`；成果沉淀在 `tasks.<id>.result` 与 `blackboard` 键值，
  后续智能体启动时上下文直接带黑板快照，**不重复计算**（省算力的核心）。
- **智能体互发消息**：复用 `steering.SteeringMailbox`（轮边界注入），tid = `群id:成员名`；
  消息以「群聊消息」形式同时落群消息流。目标未启动时排队到黑板 `pending_msgs`，启动时取走注入。
- **每智能体单飞队列**：同一 agent 的消息串行处理（`_agent_locks`），跨 agent 并行——
  本地模型并发抢显存的问题从根上避免。
- **插话联动**：用户在群里插话（`join_group`）入待处理队列 `_pending_joins`，协调者每轮
  `_drain_joins` 消费，运行中插入的插话**下一轮自动带进协调者上下文**。
- **文件隔离**：群级 `file_isolation` 开关，开启时成员 bash 的 cwd 切到群专属目录
  `~/.dsone/swarm/work/<gid>/`，多群成员互不踩文件；`_member_context` 注入隔离提示。
- **专属工具钩子**：`swarm_plan`（协调者派活 / 插话 / 收尾）与 `swarm_mention`（成员 @ 其他智能体）
  走 `_execute_tool` 的 `custom_handler` 钩子，不污染内置工具表。

### 落盘结构

```
~/.dsone/
├── agents/<agent_id>.json          # 智能体注册表
├── swarm/groups/<gid>/group.json   # 群定义 + 消息流
├── swarm/work/<gid>/               # 文件隔离时的群专属工作目录
└── orchestration/swarm-<gid>.json  # 群黑板（复用 Blackboard）
```

### 前端

独立页面 `static/swarm.html` + `app-swarm.js`（协同作战室）：左成员栏（状态点）、中时间线
（波次分组 + @提及连线）、右成果面板（黑板键值 + 任务状态）、底部插话输入框。
顶栏「🐝 协同群」按钮进入。SSE 沿用 `fetch stream + \n\n 切块` 模式，事件族 `swarm_start /
swarm_dispatch / swarm_member_done / swarm_event / swarm_done`。

### API

见 [07 API 与语音](docs/07-api-voice.md) 的 `/api/swarm/*` 一览。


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
