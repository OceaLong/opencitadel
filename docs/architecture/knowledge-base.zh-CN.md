# 知识库

[English](knowledge-base.md)

知识库是按归属作用域隔离的文档集合，Ask 与 Agent Run 可以从中检索并给出引用。它可读的
内容永远是一个**不可变的已发布版本**：增删文档或重建索引都不会修改线上索引。每次变更都会
在一个持久化的 `kb_ingest` Run 中构建候选版本，校验通过后在同一事务里切换
`knowledge_bases.active_version_id`。会话固定绑定它读取的具体版本，因此发布新版本不会改变
已有对话。

本章同时介绍长期记忆：它与知识库共用 Embedding 路径，但没有版本化。

## 数据模型

| 概念 | 表 | 作用 |
| --- | --- | --- |
| 知识库 | `knowledge_bases` | 归属作用域资源；`active_version_id`、展示计数、`settings`、软删除 `deleted_at`。 |
| 版本 | `knowledge_base_versions` | 候选或已发布快照：`parent_version_id`、`build_id`、`request_key`、`state`、冻结的 `embedding_space`、`capabilities`、`degraded_reasons`、`metrics`、`published_at`。部分唯一索引保证每个知识库最多一个 `building` 版本。 |
| 逻辑文档 | `knowledge_documents` | 稳定的文档身份（`source_type`、`source_ref`、`file_id`）。 |
| 文档修订 | `knowledge_document_revisions` | 不可变的 `source_digest`、持久化的 `parsed_blocks`、`page_count`、处理状态。 |
| 清单 | `knowledge_base_version_documents` | 有序的 `(version_id, document_id, document_revision_id)` 闭包，含每条的状态。 |
| 分块 | `knowledge_chunks` | 父块与子块，含 `content_tsv` 和可选的 1536 维 `embedding`（pgvector HNSW，余弦）。 |
| 图谱 | `knowledge_entities`、`knowledge_relations`、`knowledge_entity_refs` | GraphRAG 节点、带证据分块的边、实体到文档的引用。 |
| 会话绑定 | `session_resource_bindings` | 会话读取的版本；每个会话每类资源一条 `is_current`，历史保留。 |
| 保留钉 | `resource_pins` | 为某个持有方（如评测归档）保住固定版本（或交付物、文件、内容）。 |

每个分块和图谱行都同时带 `kb_id` 与 `version_id`；派生数据从不跨版本共享。领域类型见
`api/app/domain/models/knowledge_base.py` 与 `api/app/domain/models/knowledge_version.py`。

## 构建流水线

![知识库候选构建](../assets/diagrams/knowledge-ingestion-funnel.png)

**准入。** `KnowledgeBaseService`（`api/app/application/services/knowledge_base_service.py`）
通过 `KnowledgeVersionBuilder`（`api/app/domain/services/knowledge_base/version_builder.py`）
把一次变更变成候选：锁定知识库，创建一个以当前生效版本为父版本的 `building` 版本，复制父
清单并应用新增或删除。来源未变时按身份复用修订；字节变化则生成新修订。同一事务内准入一个
`kb_ingest` Run（`RunFamily.KB_INGEST`，幂等键 `resource-build:<build_id>`）。若冻结策略中
`knowledge_base.vector_enabled` 为真，准入会在调用方的工作单元内解析 `embedding` 绑定，并把
`EmbeddingSpaceDescriptor` 冻结到版本上；之后构建拒绝在任何其他空间中写向量
（`EMBEDDING_SPACE_MISMATCH`）。

**来源。** `POST /documents` 接受 `file_ids`（来源类型 `upload`，`.zip` 归档为 `zip`），或
带 `web`、`confluence`、`feishu` 来源类型的 `urls`。URL 必须是公网地址
（`validate_public_url`）。`HttpWebDocumentGateway`
（`api/app/infrastructure/external/knowledge/web_connector.py`）在请求时按 Operations Policy
中 `source_access` 的允许/拒绝列表抓取（安全跟随重定向，只允许 80/443 端口），抓到内容的摘要
即修订的 `source_digest`。

**执行。** `KnowledgeBuildActivityHandler`
（`api/app/application/execution/activities/resource_build.py`）在
`KBIngestionRunner.run_build`（`api/app/domain/services/knowledge_base/ingestion_runner.py`）
中运行流水线，以带栅栏的旁路进度上报。Runner 会为 `parse`、`chunk`（同时写向量）、
`keyword_index` 以及开启时的 `graph` 发出步骤事件；百分比按 Handler 固定的阶段表（`parse`、
`chunk`、`keyword_index`、`vector_index`、`graph`、`validate`、`publish`）计算。运行前
Runner 会核对版本冻结的 Embedding 空间与 Activity 输入一致，否则以
`EMBEDDING_SPACE_MISMATCH` 失败。GraphRAG 与 OCR 使用调用方的 Chat 绑定；解析不到时降级
而不是让整次构建失败，OCR 还要求模型 `capabilities.vision` 为真。

1. **解析。** 已有 `parsed_blocks` 的修订直接复用；其余由
   `api/app/domain/services/knowledge_base/parsers.py` 解析（PDF 优先 PyMuPDF、回退 pypdf，
   DOCX、PPTX、XLSX/XLSM，Markdown/文本/CSV/JSON，其他按文本），最多 `document.max_pages`
   页；超过 `document.max_bytes` 的部分截断并给出警告。`ocr.mode` 不为 `off` 且 PDF 提取
   文本少于 32 个字符时，页面被渲染后发给视觉模型（`ocr_service.py`，最多 `ocr.max_pages`
   页）。提取不到文本的文档失败；全部文档失败时候选以 `DOCUMENT_PARSE_FAILED` 失败。
2. **分块与向量化。** `KBChunker` 生成父块（`chunk.parent_max_chars`）和子块
   （`child_max_chars`、`overlap`），向量开启时通过 `KBVectorService` 为子块写向量。只要有
   一个子块没有向量，该版本就不可向量检索。分块出错时候选失败。
3. **关键词索引。** 候选分块带 jieba 分词后的 `content_tsv` 写入（`zh_tokenizer.py`），此
   阶段必选。
4. **图谱（可选）。** `GraphBuilder` 用 Chat 模型从父块中抽取实体与关系，受
   `graphrag.max_parent_chunks_per_doc`、`max_chunks`、`max_llm_calls`、`max_tokens`、
   `concurrency` 与持久化的 `deadline_seconds` 约束。游标、计数和截止时间都检查点到版本
   `metrics`，Activity 恢复后沿用同一份预算。
5. **校验与发布。** 已提交的索引指标必须至少有一个已索引文档和一个子块，且已索引数加失败数
   等于清单条数。随后 `publish_candidate` 比较 `expected_active_version_id` 与当前指针，并在
   同一工作单元内写入版本状态、能力、原因和指标，切换指针，更新文档与知识库投影。CAS 失败
   则候选失败。

### 结果

| 事件 | 候选 | 生效版本 |
| --- | --- | --- |
| 所有文档解析失败 | `failed`（`DOCUMENT_PARSE_FAILED`） | 不变 |
| 部分文档解析失败 | 发布为 `degraded`，`DOCUMENT_PARTIAL` | 前进 |
| 分块、关键词索引、闭包校验或 CAS 失败 | `failed` | 不变 |
| 冻结的 Embedding 空间不一致，或修订策略为 `verified_only` | `failed`（`EMBEDDING_SPACE_MISMATCH` / `EMBEDDING_REVISION_UNVERIFIED`） | 不变 |
| 开启向量但并非所有子块都有向量 | 发布为 `degraded`，`EMBEDDING_UNAVAILABLE`，`vector_search=false` | 前进 |
| 图谱触达预算、截止时间或上限 | 发布为 `degraded`，`GRAPH_PARTIAL` | 前进 |
| 图谱抽取或持久化失败，或没有 Chat 模型 | 发布为 `degraded`，`GRAPH_UNAVAILABLE` | 前进 |
| Run 被取消 | `failed`；Run 为 `cancelled` | 不变 |

关闭向量和图谱的纯关键词构建会以 `ready` 发布，`vector_search=false`、
`graph_search=false`，没有降级原因。版本能力固定为 `keyword_search`、`vector_search`、
`graph_search` 三项。

## 状态

![版本与修订状态](../assets/diagrams/knowledge-version-lifecycle.png)

`KnowledgeVersionState` 为 `building`、`ready`、`degraded`、`failed`；只有带 `published_at`
的 `ready` 与 `degraded` 版本可读。`DocumentRevisionState` 为 `uploaded`、`parsing`、
`parsed`、`indexing`、`indexed`、`failed`。`parsed` 只表示提取成功；只有处于已发布版本中、
状态为 `indexed` 的修订才能被检索。Run 本身使用内核状态（`new`、`queued`、`running`、
`waiting`、`completed`、`failed`、`cancelled`）；版本状态是产品状态，不是第二套生命周期。

## 检索

`KnowledgeRetriever`（`api/app/domain/services/knowledge_base/retriever.py`）总是收到一个
显式的 `version_id`：

1. **关键词。** 查询分词并去掉停用词；PostgreSQL 用 `ts_rank` 配合
   `plainto_tsquery('simple', …)` 对子块排序，命中不同关键词越多越靠前（`bm25_top_k`，
   默认 20）。
2. **向量。** 仅当策略开启向量且版本具备 `vector_search` 时：查询在版本冻结的空间内向量化，
   按余弦距离匹配（`vector_top_k`，默认 20）。向量化或 SQL 出错时退回纯关键词，并记
   `EMBEDDING_UNAVAILABLE`；与当前 Embedding 绑定的空间不一致则直接抛出
   `EMBEDDING_SPACE_MISMATCH`。
3. **融合。** 使用 `rrf_k`（默认 60）做倒数排名融合。
4. **图谱扩展。** 开启且版本具备 `graph_search` 时，以命中结果的父块为种子，沿关系扩展
   相关分块；扩展失败时本次查询关闭图谱检索（`GRAPH_UNAVAILABLE`）。
5. **父块。** 为候选挂上父块。
6. **重排。** `rerank.enabled` 且有可用 Chat 模型时，在 `rerank.timeout_seconds`（默认 30）
   内重排；出错则保留融合顺序。最多返回 `min(limit, final_top_k)`（默认 8）条结果。

每条结果和图谱证据都带 `KnowledgeCitation`（`knowledge_base_id`、`version_id`、
`document_revision_id`、`doc_id`、`page_no`、`chunk_id`）。展开原文使用
`GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content`，
参数为 `page`、`cursor`、`limit`；游标绑定到该版本和文档。

## 会话绑定与保留钉

`POST /api/knowledge-bases/{kb_id}/sessions`（模式 `ask` 或 `agent`，可选
`knowledge_base_version_id`）、带 `knowledge_base_id` 的 `POST /api/sessions`（模式默认
`ask`）以及定时 Agent 任务都通过 `ResourceGuardService` 校验版本，并在
创建会话的同一事务中写入 `session_resource_bindings`。执行时再次授权该绑定，把同一个
`version_id` 传给检索；绑定缺失、跨租户、指向 building/failed 或未发布版本时一律失败关闭。
`POST /api/sessions/{id}/resource-bindings/knowledge_base/upgrade` 新建当前绑定，旧绑定作为
历史保留。

`resource_pins`（`api/app/infrastructure/repositories/db_resource_pin_repository.py`）为某个
持有方（例如评测归档）保住固定版本。保留钉从不授予访问权：每次使用都会在调用方作用域内重新
解析资源。

## 版本垃圾回收

`ResourceVersionGCService`（`api/app/application/services/resource_version_gc_service.py`）
通过 Operations Policy 显式开启：

```yaml
resource_gc:
  knowledge_base:
    enabled: false
    retention_count: 10      # 每个知识库始终保留的最新版本数
    retention_min_days: 30   # 比这更新的版本始终保留
    batch_size: 50           # 每个 tick 处理 1-500 个版本
```

调度器 leader tick 在独立续租的 Redis 租约（`scheduler:knowledge-version-gc`）下运行它。版本
只有同时满足以下条件才可回收：超出保留名次和保留天数、不是生效版本、未被任何会话绑定引用
（包括历史绑定）、没有保留钉、不是 `building`。每个候选在删除前还会对知识库和版本加
`FOR UPDATE` 锁重新确认，然后删除其闭包（图谱、分块、清单、不再被引用的修订和文档），见
`api/app/infrastructure/repositories/version_gc_base.py`。

## 长期记忆

`MemoryService`（`api/app/application/services/memory_service.py`）把条目写入
`memory_entries`，带 `scope`（`global` / `session`）、`source`（`manual`、`auto_extracted`、
`tool_save`）、标签和使用计数。Execution Policy 中 `memory.vector_enabled` 为真（默认
`false`）时，条目和
查询通过 `embedding` 绑定向量化并保存 `embedding_space_digest`；召回把时间衰减排序与同一空间
内的向量检索结合起来。`memory.recall_mode` 取 `always`、`on_demand`（仅当 Run 请求时）或
`off`；`recall_limit` 默认 20。

## API 参考

位于 `/api/knowledge-bases`（需要已认证的工作区作用域）：

| 方法与路径 | 用途 |
| --- | --- |
| `POST /`、`GET /`、`GET /{kb_id}` | 创建、列表、读取。 |
| `DELETE /{kb_id}`、`GET /deleted`、`POST /{kb_id}/restore`、`DELETE /{kb_id}/purge` | 回收站：软删除、列表、恢复、永久清除。 |
| `POST /{kb_id}/documents` | 添加来源（`file_ids` 或 `urls`，以及 `source_type`），启动候选构建。 |
| `GET /{kb_id}/documents`、`DELETE /{kb_id}/documents/{doc_id}` | 列出文档；通过新候选移除文档。 |
| `GET /{kb_id}/versions`、`GET /{kb_id}/versions/{version_id}` | 版本及其能力、降级原因、构建状态。 |
| `POST /{kb_id}/builds` | 重建索引：基于生效清单的新候选。 |
| `POST /{kb_id}/builds/{build_id}/retry`、`.../cancel` | 重试失败候选（基于其清单新建候选），或取消其 Run。 |
| `GET /{kb_id}/versions/{version_id}/graph` | 图谱分页（`q`、`cursor`、`limit` ≤ 100）；不可用时返回 `capability=false` 与空数据。 |
| `GET /{kb_id}/versions/{version_id}/documents/{doc_id}/content` | 按版本查看原文。 |
| `GET /{kb_id}/ingest` | 当前 building 候选的 Run 公开事件 SSE 流。 |
| `POST /{kb_id}/sessions` | 创建绑定到某版本的 Ask 或 Agent 会话。 |

记忆：`GET|POST /api/memories`、`GET|PUT|DELETE /api/memories/{entry_id}`。
会话绑定：`GET /api/sessions/{id}/resource-bindings`、`POST .../{resource_kind}/upgrade`、
`GET .../{resource_kind}/available-versions`。

## 配置

Execution Policy 的 `knowledge_base` 段（`api/app/domain/runtime_policy/execution.py`）；初始
种子设置 `vector_enabled=false`、`rerank.enabled=false`、`graphrag.enabled=false`、
`ocr.mode=off`：

| 字段 | 默认值（schema） |
| --- | --- |
| `vector_enabled` | `true`（种子 `false`） |
| `chunk.parent_max_chars` / `child_max_chars` / `overlap` | 2000 / 400 / 50 |
| `retrieval.vector_top_k` / `bm25_top_k` / `rrf_k` / `final_top_k` | 20 / 20 / 60 / 8 |
| `rerank.enabled` / `timeout_seconds` | `true`（种子 `false`）/ 30 |
| `graphrag.enabled` | `true`（种子 `false`） |
| `graphrag.max_parent_chunks_per_doc` / `max_chunks` / `max_llm_calls` / `max_tokens` | 200 / 10000 / 10000 / 1000000 |
| `graphrag.concurrency` / `deadline_seconds` | 3 / 300 |
| `ocr.mode` / `max_pages` | `vision_llm`（种子 `off`）/ 50 |
| `document.max_bytes` / `max_pages` | 50 MiB / 1000 |

schema 接受 `ocr.mode=rapidocr`，但并未实现 RapidOCR 引擎，构建时按 `vision_llm` 处理。知识库
`settings.embedding_revision_policy` 设为 `verified_only` 时，目前所有向量构建都会被拒绝，
因为没有适配器能验证 Embedding 版本不可变；请保持默认 `allow_unverified`。

## 运维要点

- 开启向量、GraphRAG 或 OCR 只影响新构建。调用 `POST /builds` 重建；已解析文本会被复用，
  所以后来再开 OCR 不会重新提取已解析的修订。
- 更换 Embedding 绑定后，旧版本的向量查询会以 `EMBEDDING_SPACE_MISMATCH` 失败，需要重建。
- 软删除的知识库在 `RECYCLE_BIN_RETENTION_DAYS`（默认 30，`0` 关闭）后由调度器 leader tick
  清除，见[自动化与交付物](automation-artifacts.zh-CN.md)。
- 操作流程见[知识库教程](../tutorials/02-internal-knowledge-base.zh-CN.md)；模型配置见
  [推理](inference.zh-CN.md)。
