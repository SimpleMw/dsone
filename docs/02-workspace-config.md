# 工作空间与系统配置

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- 工作空间（文件夹地址）与会话（时间命名的文件夹）
- 系统配置（config.json）

---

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
