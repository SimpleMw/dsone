# API 与语音

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- API 一览
- 语音输入与朗读（本地 ASR / 可配 TTS）

---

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
