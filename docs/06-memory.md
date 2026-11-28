# 长期记忆与会话归档

> 本页由项目 README 拆分而来，内容与命令保持原样。返回 [README](../README.md) · 查看 [全部文档](../README.md#文档索引)。

## 本页章节

- 长期记忆（memory：Markdown 笔记 + 向量检索）
- 记忆固化与软聚类树
- 会话归档与历史检索

---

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

### 检索管线（三路 + 可选重排）

`memory.search` 与记忆预检索共用同一检索入口（`tools._memory_search_hits`），
按「主题 + 正文」去重后合并：

| 路 | 原理 | 擅长 |
|---|---|---|
| L1 索引路由 | query 命中主题名 / tags / 首行描述 → 该主题全部条目纳入 | 主题记忆整段召回（索引由 `list` 自动生成，tags 随 `append` 写入） |
| 子串路 | 对 Markdown 各行做大小写不敏感子串匹配 | 精确关键词命中，零依赖 |
| 向量路 | 查询 embed 后在 SQLite 向量库做余弦检索（top-k） | **零字符重叠的语义命中**（「家里养的什么动物」能命中「养了只狗」） |

可选 L3.5 重排：`rerank_enabled` 开启且候选 ≥3 时，由 27B 模型按相关性重排
（`rerank_top_k` 限制参与重排的候选数；超时 / 格式错误静默回退原序）。

向量路仅在模型就绪时生效；`memory.append` 写入时自动 embed 并 upsert 进向量库
（条目 ID = `sha1(topic + 行)[:12]`，确定性生成，重复写入幂等）。

### 记忆预检索（prefetch）

模型不必主动调 `memory.search`：每轮回合开始，服务端自动检索与用户当前消息相关的
记忆（`app/memory_prefetch.py`），以独立 user 消息注入上下文（末条 user 之前的
「【相关长期记忆】」块，前端不渲染成用户气泡）。与缓存纪律绑定：

- 块插在**末条 user 之前**——末条 user 保持纯净，KVMem 以末条 user 为 query 的检索质量不受影响；
- 块 ID 形如 `mem:<digest>`（digest = 命中行集合 sha1 前 12 位，与顺序无关），内容确定，
  写盘后**永不改写 / 重排**（与 `_runtime_base` 同纪律）；
- **指纹去重**：同一 digest 已出现在本会话历史中则不再注入——块数量 ≈ 话题切换次数
  而非轮次数，历史不被记忆块灌水；
- 落盘时块按同一相对位置写进 `context.json` / `agent-history.json`；下一轮
  `merge_disk_trace` 按锚点（末条 user 的 ID）把块补回锚点之前，与本轮模型所见
  逐 token 一致，前缀缓存零损失；
- 主对话回合与 `run_tasks` 子任务（`run_job`）同一条纪律；任何异常静默降级，
  绝不影响回合主流程。

配置（`tools.memory`）：`prefetch_enabled`（默认开）/ `prefetch_top_n`（默认 3，
注入条数上限）/ `prefetch_min_chars`（默认 4，短于此长度的用户消息不触发）。

### 回填与对账（`app/backfill.py`）

手改 / 手删笔记（绕过 memory 工具）会让向量库失同步；存量笔记首次入库也用它。
在项目根目录跑一次即收敛：

```bash
python -m app.backfill            # 回填缺失条目 + 清理孤儿（向量库有、Markdown 已删）
python -m app.backfill --dry-run  # 只报告不写库
```

ID / 主题规则与增量写入同源，重复执行幂等；脚本内置模型就绪等待（预热是后台线程）。


### 记忆固化与软聚类树（`app/memory_consolidate.py` / `app/memory_tree.py`）

记忆条目是「平铺分型条目（真相源）+ 派生视图」：固化把零散条目归纳成更紧凑的
Markdown，聚类树把条目按语义组织成可路由的层级，两者都**不改变条目级检索的
正确性**——固化前后条目数不膨胀、保留行逐字一致，树损坏时检索自动回退原三路。

**条目类型**：`[YYYY-MM-DD HH:MM] [类型] 正文`，类型枚举 `[能力]`（事/技能）、
`[事实]`（物）、`[约定]`、`[偏好]`；旧行无类型按 `legacy` 解析。`memory.append`
新增可选 `type` 参数，`list` 输出自动剥掉类型前缀。

**固化（P1）**：后台 daemon 每 6 小时巡检（首查延迟 5 分钟），满足「新增 ≥ 5 条」
或「总量 ≥ 40 条」时触发；也可手动 `python -m app.memory_consolidate [--topic X]
[--dry-run] [--force]`。LLM 重写后过校验器：行数不膨胀、保留行正文逐字一致
（允许补类型）、合并行相似度 ≥ 0.6 判为合法合并、< 0.6 判为新行非法改写；
时间戳被篡改的「逐字拷贝行」一律拒绝。落盘走原子替换（`os.replace`），写前快照
到 `memory/.archive/`（保留 7 天），随后同步向量库（删旧 ID、重嵌新行）。

**软聚类树（P2）**：`memory/.tree.json`（派生层，损坏 / 条目集变化自动重建）。
numpy 凝聚层次聚类（average linkage + 余弦距离，平手按序号保证确定性），2~3 层：
topic root → 语义簇 → super 归并（簇质心间 ≥ 0.55 合并，层内簇上限 6）。条目与
次级簇质心 ≥ 0.85 时挂 `secondary_entry_ids`（多归属 DAG）。节点摘要由 LLM 归纳
（temperature=0，失败退化前 3 条拼接）并预计算向量。

**树路由**：`memory.search` 先拿 query 向量与各非 root 节点摘要向量点积，最高分
≥ 0.45 时子串路 / 向量路收窄到该分支行集合（`tree_lines`），未命中或模型未就绪
则原三路逐字原样走通（保险丝）。实测「重启服务的方法」→ 0.668 命中重启簇，
无关 query 最高分 < 0.45 全部回退。`memory` 工具新增 `action="tree"` 纯浏览树
结构（不检索）。

回归：`tests/test_memory_consolidate.py`（18 项）与 `scripts/test_memory_tree.py`
（6 项），均纯桩断言，已登记 `tests/groups.json` unit 组。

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
