# MCP、Skills 与日志面板

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- MCP 服务器（外部工具接入）
- Skills（按需加载的专业技能）

---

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
