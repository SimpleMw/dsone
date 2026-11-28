# 上下文管线与缓存

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- 上下文分层管线（拆给大模型）
- 逐条上下文控制与归档

---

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
