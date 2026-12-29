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
| GET | `/styles.css` `/app-*.js` 等 | 提供 `static/` 下的本地资源（无 CDN） |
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
| GET  | `/api/voice` | 语音能力状态（enabled / ready / loading / vad / 音色 / 语速 / 模型目录 / `tts_engine` / `tts_model` / `tts_sample_rate` / `tts_en_lexicon`） |
| POST | `/api/asr` | body 为 16kHz 16bit 单声道裸 PCM → `{ok, text, segments, duration, vad, empty}` |
| POST | `/api/tts` | `{"text","sid","speed","stream":1}`；stream=1 返回 `[u32长度][WAV帧]…` 分帧流，省略 stream 返回单个 WAV |


## 语音输入与朗读（本地 ASR / 可配 TTS）

识别全程本地：`sherpa-onnx` + SenseVoice + Silero VAD（断句），不上传音频；朗读后端由 `voice.tts_engine` 选择（`auto` / `edge` 在线，`kokoro` / `matcha` / `melo` 本地）。**项目默认与当前生效配置均为 `voice.tts_engine=matcha`**，即 `matcha-icefall-zh-en` 修复版（离线、中英混读、首帧最快）。模型放 `models/voice/`（二进制不入库，手动放置，见下方「部署前置」）。

**交互**

- 🎤 点一下开始录音，说话停顿约 0.9s 自动断句识别，文字按序追加到输入框（边说边出字）；再点一下停止并收尾。状态条显示时长、实时音量、识别进度，180s 自动停止。
- 🔊 每条回复可朗读：服务端逐句合成、逐句下发，前端 Web Audio 队列边收边播，本地 Matcha 稳态首帧约 0.06s（在线 edge 1.5~2.3s）；再点一次停止。重复点同一条走本地缓存。
- ⚡ 自动朗读开启时走**增量朗读**：模型流式吐字期间按标点切成短块，成句立刻 POST 合成，音频帧排进同一条 Web Audio 时间轴，边出字边出声；`done` 只负责冲刷末尾残句并收尾。全程没成句的短回复退回原整段朗读；手动点「🔊 朗读」始终是整段流式路径。

**三个独立开关**（2026-12-02 解耦；`voice.enabled=true` 时显示，关闭语音则三个按钮一起隐藏）

| 开关 | 位置 | 行为 | 持久化 |
| --- | --- | --- | --- |
| ⚡ 自动发送 | 输入区 🎤 旁 | ASR 断句后直接发送（在途则排队），不留在输入框；**不发** `voice_mode`，Agent 工具与思考完整保留 | `localStorage` 键 `dsone_voice_auto_send`，默认关 |
| 🔊 自动朗读 | 顶栏右上角 | 生成过程中按句增量朗读（首句到即出声）；`done` 只冲刷残句，短回复退回整段朗读 | `localStorage` 键 `dsone_voice_auto_read`，默认关 |
| 🎧 语音对话模式 | 输入区 | 兼容原一键模式：自动发送 + 自动朗读 + 服务端 `voice_mode`（关思考 / 收窄工具 / 简短口语化）三件事一起开 | 本会话，不落盘 |

三者按「或」合并生效：任一开关打开即执行对应动作，互不覆盖；🎧 开启时两个独立开关显示为「生效中」高亮，退出 🎧 后恢复各自持久化偏好。三个按钮由同一处统一绘制，`initVoiceAutoToggles()` 必须在 `const _voice` 定义之后调用（否则触发 TDZ 报错，中断整个前端脚本）。

**实现要点**

- 采集用 AudioWorklet 直采 16kHz Int16 PCM（不占主线程、不丢帧）；不支持时回退 ScriptProcessor + 抗混叠降采样。输出经 0 增益节点，不会把麦克风回放出来。
- 服务端 Silero VAD 精切并给每段加 200/250ms padding，避免吞首尾字；模型缺失才回退自适应能量法；判定全静音直接返回空文本，不让 ASR 幻觉出文字。
- Kokoro 挂三语言 lexicon + 中文 date/number/phone FST + dict_dir，中英混读、日期、电话、金额才不会逐位念数字；长回答按句流式朗读，不再截断到 1000 字。
- ASR / TTS 各一把锁互不阻塞；启动后台预热模型并跑一次短合成；合成结果有 LRU 缓存。
- **增量朗读（2026-12-02）**：一个 `play` / 一个 AudioContext 贯穿整轮，句子请求串行发送（与服务端 `_TTS_LOCK` 单引擎对齐），帧队列边到边排进播放时间轴，句间不留缝。`delta_retract` 会停掉朗读并撤回被撤正文，后续最终答案从新前缀起算、不重读旧内容；切走会话期间累积的正文在切回后首个 delta 自动补送；流异常 / 中断由两条 finally 兜底收尾；用户手动朗读进行中自动让位。整段 LRU 缓存只给手动朗读用（增量文本随生成变化，key 不成立），服务端按句请求天然命中句级缓存。
- **edge 块级流式（2026-12-02）**：`stream=1` 且引擎为 `edge` / `auto` 时，服务端用 `Communicate.stream()` 收 MP3 包，累积字节用 miniaudio 全量解码、取相对上次的增量切片，每 8 包（约 0.48s）发一个完整 WAV 帧。前端协议与播放代码零改动，`decodeAudioData` 直接能播，不需要 MSE / 裸 PCM 改造；非流式 `/api/tts` 仍按整块合成，帧间 0.1s 停顿不受影响。缓存 key 只在 edge/auto 下区分增量变体，Kokoro 的历史缓存不会因升级而 miss。
- 实测（2026-12-02，本机 Kokoro int8）：单句稳态首帧 ≈1.5s、RTF≈0.75；`tts_threads` 4 / 8 / 12 几乎无差异，不要盲目加线程和本地 LLM 抢 CPU。重启后 HTTP 实测：短句首帧 **1.31s**、40 字块 **2.25s**。
- 实测（edge-tts 在线，`stream()` 逐包）：首包 **1.5~2.3s**（WebSocket 握手 + 服务端起合成，不是预估的 0.2~0.5s），每包约 720B / 0.06s，前 k 包单独解码均成功且 PCM 是稳定前缀。同一段 21s 音频：整块 `save()` 首帧 2.33s / 总下载 8.52s / 4 帧；增量帧首帧 **1.93s** / 24 帧（每帧 0.96s）/ 总下载 19.39s。结论：增量削掉的是「等整块 MP3 下完」的长尾和尾部长尾抖动，首声只快约 0.4s，但总下载更依赖持续网络；**默认 `matcha` 不受影响**（本地路径本来就是句级流式），想要在线音质才切 `auto` / `edge`。
- **多本地引擎（2026-12-03）**：`tts_engine` 新增 `matcha` / `melo`。三者共用同一套逐句流式 WAV 帧协议，采样率取引擎实际 `sample_rate` 写进 WAV 头（Kokoro 24k / Matcha 16k / Melo 44.1k），前端 `decodeAudioData` 自适应、播放链路零改动。切换引擎时 `_get_tts()` 按模型指纹重建单例，缓存 key 已含引擎名，不会串音。`GET /api/voice` 新增 `tts_model` / `tts_sample_rate` 字段。
- **Matcha 的英文 OOV 修复**：官方 `matcha-icefall-zh-en` 转换包只带中文 `lexicon.txt`，英文单词被当 OOV 跳过；它的 `tokens.txt` 含 IPA 音素集，额外挂一份 `lexicon-us-en.txt`（与 Kokoro 同源）后英文能正确读出。SenseVoice 回听：修前「机器学习很有用，**A** 是…」，修后「…**machine learning** 是其中的一个方向，**let's go together**」。**标贝 22k 版不能这样补**——它的 2060 个 token 全是中文拼音，挂英文词表只会合成出乱码（实测 ASR「管联层略操」）。
- **中文数字归一化**：Matcha / Melo 的 date/number FST 覆盖不全（原文「2026 年 12 月 3 日」被读成「2026 年第121月3N日」），送引擎前把阿拉伯数字换成汉字读法（年份/订单号逐位、1~2 位按数值、小数读「点」、百分号读「百分之」），并收掉汉字与年月日之间的空格。Kokoro 自带 FST 已能正确处理，保持原文不做二次归一化。
- 实测（2026-12-03，同一段含日期+订单号+machine learning 的文本，speed 1.3）：Kokoro 24k 首帧 5.51s（含模型加载）、Matcha 16k **2.11s**、Melo 44.1k 2.42s；稳态 RTF 分别约 0.78 / **0.02~0.03** / 0.14。Matcha 混读回听「今天是2026年12月3日，machine learning很有用。Let's go together」。
- **定稿（2026-12-03）**：选定「Matcha zh-en 修复版」为项目默认——`_VOICE_DEFAULTS` / `config.example.json` 的 `tts_engine` 均为 `matcha`，`tts_chunk_chars` 为 `40`（首句延迟最优，不再依赖本机用户配置）。英文词表改为**双路径查找**：先看 `matcha-zh-en/lexicon-us-en.txt`，缺失时自动复用 `kokoro-int8-multi-lang-v1_0/lexicon-us-en.txt`，重新解压官方包也不会退化成吞英文；`GET /api/voice` 新增 `tts_en_lexicon` 布尔字段供部署自检。服务重启后 HTTP 实测：首帧 **0.06s**、整段 0.18s、4 帧 / 7.35s 音频、RTF **0.02**。

**部署前置（Matcha zh-en 修复版）**

```
models/voice/
├── matcha-zh-en/                  # matcha-icefall-zh-en（sherpa-onnx 官方转换包）
│   ├── model-steps-3.onnx
│   ├── vocos-16khz-univ.onnx
│   ├── tokens.txt
│   ├── lexicon.txt                # 官方自带，仅中文
│   ├── lexicon-us-en.txt          # 修复关键：英文 IPA 词表（可从下一目录复制）
│   ├── date-zh.fst / number-zh.fst / phone-zh.fst
│   ├── dict/  espeak-ng-data/
├── kokoro-int8-multi-lang-v1_0/
│   └── lexicon-us-en.txt          # 同源词表，Matcha 目录缺它时的自动回退
└── silero_vad.onnx  +  SenseVoice 目录（ASR 用）
```

模型二进制不入库（`.gitignore` 忽略 `/models/`），从 sherpa-onnx 官方 pretrained TTS 模型页下载 `matcha-icefall-zh-en` 解压即可；**别用标贝 22k 版**，它的音素集全是中文拼音，挂英文词表只会出乱码。`lexicon-us-en.txt` 两处都没有时朗读仍可用，但英文单词会被吞，`tts_en_lexicon=false` 会明确报出来。模型没放且不想下载时，把 `tts_engine` 切回 `auto` / `edge`（在线，需联网）或 `kokoro`（本地 24k），设置面板保存即热生效。

自检：

```bash
curl -s --noproxy '*' -H "X-DSone-Token: <你的 token>" \
  http://127.0.0.1:4466/api/voice
# 期望：tts_engine=matcha, tts_model=matcha, tts_sample_rate=16000,
#       tts_en_lexicon=true, tts_voices 仅 1 项（sid=0）
```

**配置**（config.json 的 `voice` 段；改完重启或 POST `/api/config/reload`）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` / `model_dir` | `true` / `""` | 总开关 / 模型目录（留空 = 项目根 `models/voice/`） |
| `tts_engine` / `tts_edge_voice` | `matcha` / `zh-CN-XiaoxiaoNeural` | TTS 后端：`auto`=edge 在线优先失败回退 Kokoro；`edge`=仅在线；`kokoro`=本地 24k 54 音色；`matcha`=本地 16k 中英混读（**项目默认，修复版**）；`melo`=本地 44.1k 中英混读 / edge 音色 |
| `asr_threads` / `asr_max_input_sec` | `4` / `180` | 识别线程 / 单次音频上限 |
| `vad_model` / `vad_threshold` | `""` / `0.5` | VAD 模型路径（留空自动找 `silero_vad.onnx`）/ 语音概率阈值 |
| `vad_min_silence` / `vad_min_speech` | `0.3` / `0.15` | 段尾静音封段时长 / 最短语音段（秒） |
| `tts_threads` / `tts_sid` / `tts_speed` | `4` / `47` / `1.0` | 合成线程 / 音色（默认中文女声，0~53）/ 语速（0.5~2.0） |
| `tts_chunk_chars` / `tts_max_chars` / `tts_cache_size` | `40` / `6000` / `24` | 送引擎的文本块长度（增量朗读首句延迟，实测 30~40 最佳）/ 单次文本上限 / LRU 条数 |

**朗读音色**：默认 `47 = zf_xiaoxiao`（晓晓，中文女声，仅 `kokoro` / `auto` 回退生效）。本地 Kokoro 模型共 **54 个音色（sid 0~53）**，其中 8 个中文音色已放进设置面板；越界 sid 会被 clamp 到 `53 = em_santa`（英文男声），UI 里不要给出 >53 的值。**`matcha` / `melo` 是单音色模型**，忽略 `tts_sid` 强制用 0，`GET /api/voice` 的 `tts_voices` 也只返回一项。

| sid | 音色 | 说明 |
| --- | --- | --- |
| 47 | `zf_xiaoxiao` | 晓晓 · 中文女声（默认，吐字清楚） |
| 46 | `zf_xiaoni` | 晓妮 · 中文女声 |
| 45 | `zf_xiaobei` | 晓贝 · 中文女声 |
| 48 | `zf_xiaoyi` | 晓伊 · 中文女声 |
| 49 | `zm_yunjian` | 云健 · 中文男声 |
| 50 | `zm_yunxi` | 云希 · 中文男声 |
| 51 | `zm_yunxia` | 云夏 · 中文男声 |
| 52 | `zm_yunyang` | 云扬 · 中文男声 |

**在线 edge 音色**（`tts_engine=edge` / `auto`，2026-12-03 实测 `edge_tts.list_voices()` 共 8 个 zh-CN）：`zh-CN-XiaoxiaoNeural`（晓晓·女）、`zh-CN-XiaoyiNeural`（晓伊·女）、`zh-CN-YunxiNeural`（云希·男）、`zh-CN-YunjianNeural`（云健·男）、`zh-CN-YunxiaNeural`（云夏·男）、`zh-CN-YunyangNeural`（云扬·男，新闻播报）、`zh-CN-liaoning-XiaobeiNeural`（晓北·女，东北口音）、`zh-CN-shaanxi-XiaoniNeural`（晓妮·女，陕西口音）。设置面板下拉已按这份实测清单校正（删掉了不存在的「晓墨 XiaomoNeural」）。云端 Neural 语音在语气/停顿/情感上通常比本地 int8 量化模型更自然，代价是需联网、首包 1.5~2.3s。

试听样本：`output/voice-samples/dsone-音色试听对比.html`（14 段 WAV）、`dsone-本地引擎横向对比.html`（5 个本地引擎）、`dsone-免费TTS方案全景.html`（市面免费方案）、`dsone-朗读引擎最终对比.html`（定稿对比）。均为自包含页，可离线逐个对比。

改 `config.json` 的 `voice.tts_engine` / `tts_sid` / `tts_edge_voice` 即可切换，或在「设置 → 语音（朗读）」面板保存（热生效）；`GET /api/voice` 会返回当前 `tts_engine` / `tts_model` / `tts_sample_rate` / `tts_en_lexicon` 与 `tts_voices` 候选表。切换本地引擎无需重启：模型单例按指纹重建，但首次切换要加载新模型（约 2s）。

**注意**：`getUserMedia` / AudioWorklet 需要安全上下文，请用 `http://localhost:4466` 或 `http://127.0.0.1:4466` 访问；局域网 IP 的纯 HTTP 页面拿不到麦克风权限。启用 CHAT_TOKEN 时语音请求由前端统一注入令牌。

**自测**

```bash
D:/soft/miniconda/envs/myenv/python.exe scripts/test_voice.py   # 后端（有模型时含识别/合成回环）
node scripts/test_ui_voice.js                                   # 前端纯函数 + 接线断言
```
