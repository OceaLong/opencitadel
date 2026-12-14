# 教程 2：搭建并使用内部知识库

[English](02-internal-knowledge-base.md)

本教程创建一个文档知识库，观察第一个版本发布，用带引用、固定版本的方式提问，
然后在不打断读者的前提下更新内容。知识库的每次变更都会产生一个新的不可变**版本**；
会话绑定到某个已发布版本，直到你主动升级。机制说明见
[知识库](../architecture/knowledge-base.zh-CN.md)。

前提：已有一个配置了对话绑定的实例（[教程 1](01-self-host-10-minutes.zh-CN.md)）。
文本文档建索引完全不需要模型；Ask 和 Agent 回答需要对话模型。

## 1. 先决定开哪些能力

知识库处理遵循系统**执行策略**中的**知识库**分组（账号菜单 → **系统设置** →
**运行时策略**，仅管理员可改，审计员只读）。新安装默认是基础模式：

| 字段 | 新安装取值 | 依赖 | 生效时机 |
| ---- | ---------- | ---- | -------- |
| `knowledge_base.vector_enabled` | `false` | 向量嵌入用途绑定到 1536 维模型 | 新构建；已有知识库需重新索引 |
| `knowledge_base.rerank.enabled` | `false` | 任务的对话模型（无需单独的重排绑定） | 之后的 Ask/Agent 运行 |
| `knowledge_base.graphrag.enabled` | `false` | 对话用途绑定 | 新构建；已有知识库需重新索引 |
| `knowledge_base.ocr.mode` | `off` | `vision_llm`：对话绑定到开启多模态的模型 | 新增或此前解析失败的文档修订 |

`ocr.mode` 还接受 `rapidocr`，目前只是预留，尚未实现。关键词检索（BM25）始终开启。
同一分组的其他参数：`chunk.parent_max_chars`（2000）、`chunk.child_max_chars`（400）、
`chunk.overlap`（50）、`retrieval.final_top_k`（8）、`document.max_bytes`（50 MiB）、
`document.max_pages`（1000）、`ocr.max_pages`（50），以及 GraphRAG 预算（`max_chunks`、`max_llm_calls`、
`max_tokens`、`deadline_seconds`、`concurrency`）。

保存表单会激活一个新的策略修订。升级上来的实例保留原有修订；上表的基础模式取值
只用于初始化全新数据库。

> 如果 `vector_enabled=true` 却没有生效的向量嵌入绑定，发起构建会直接被拒绝
> （冲突："推理用途尚未配置模型绑定"），而不是产出降级版本。先配好绑定。

以开启向量检索为例：在**推理管理**里，在某个端点下新增一个 `embedding` 模型
（维度 `1536`），把**向量嵌入**绑定到它；再到**运行时策略**打开"启用向量索引"，
点**保存执行策略**。

## 2. 创建知识库

在左侧导航打开**知识库**（路由 `/knowledge`），点**新建知识库**。知识库属于当前
工作区（个人或团队）。刚创建时还没有已发布版本，第一次构建发布之前无法查询。

等价 API：

```text
POST /api/knowledge-bases            {"name": "Engineering Handbook"}
```

## 3. 添加文档

点**添加文档**：

- **文件**：PDF、Office、Markdown 或纯文本；上传 ZIP 会按压缩包来源处理。
- **网页**：页面 URL。URL 要通过运维策略**来源访问**分组的检查
  （`source_access.url_allowlist` / `url_denylist`）；私网和元数据地址会被拒绝，
  端口只允许 80/443。

点**添加并索引**。服务端下载每个来源、记录内容摘要、生成不可变的文档修订，并开始构建
一个**候选版本**。当前生效版本不受影响。

等价 API（文件先通过 `POST /api/files` 上传）：

```text
POST /api/knowledge-bases/{kb_id}/documents
{"file_ids": ["..."], "source_type": "upload"}
{"urls": ["https://..."], "source_type": "web"}
```

文件的 `source_type` 为 `upload` 或 `zip`，URL 为 `web`、`confluence` 或 `feishu`。

## 4. 观察构建

知识库卡片显示生效版本和正在构建的候选版本，格式为
`{state} · {phase} · {progress}%`；**查看构建**可看详情。同样的数据也可以从下面获取：

```text
GET /api/knowledge-bases/{kb_id}/versions
GET /api/knowledge-bases/{kb_id}/versions/{version_id}
GET /api/knowledge-bases/{kb_id}/ingest          （SSE 进度流）
```

版本最终处于以下状态之一：

| 状态 | 含义 |
| ---- | ---- |
| `building` | 候选版本构建中，Ask/Agent 不可用 |
| `ready` | 已发布，所有已开启能力都可用 |
| `degraded` | 已发布，但 `degraded_reasons` 列出了缺失项 |
| `failed` | 未发布；之前的生效版本继续服务 |

每个已发布版本都带 `capabilities`（`keyword_search`、`vector_search`、
`graph_search`）。基础模式的构建是 `ready`，只有 `keyword_search=true`；
没开启的能力不会让构建降级。可能出现的降级原因：

- `DOCUMENT_PARTIAL`：部分文档解析失败，已索引的文档仍可检索。
- `EMBEDDING_UNAVAILABLE`：开了向量但没建成，关键词检索照常可用。
- `GRAPH_PARTIAL`：图谱提取在 GraphRAG 预算、截止时间或单文档上限处停止。
- `GRAPH_UNAVAILABLE`：图谱提取失败，该版本不提供图检索。

所有文档都失败，或某个必需阶段失败时，候选版本为 `failed`。不要把文档数或
`ready_doc_count` 当作"可以查询"的依据，只有已发布的 `ready` 或 `degraded` 版本才算。

## 5. 带引用提问

在知识库卡片上点 **Ask**（只读知识工具的聚焦问答）或 **Agent**（完整的工具型任务）。
两者都会创建绑定到某个具体已发布版本的会话；会话上下文面板的**当前资源版本**里能看到它。

```text
POST /api/knowledge-bases/{kb_id}/sessions
{"mode": "ask", "knowledge_base_version_id": null}
```

不传 `knowledge_base_version_id` 就绑定当前生效版本。Agent 用 `kb_search` 检索
（版本有图谱能力时还有 `graph_search`），用 `get_document` 读原文。

每条引用都精确指向证据：
`(version_id, document_revision_id, doc_id, page_no, chunk_id)`；没有页码的来源
`page_no` 为空。打开引用时读取的是固定的那一版修订：

```text
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content?page=3
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content?cursor=...
```

响应包含 `document_revision_id`、有序的 `items`、`total`、`truncated` 和
`next_cursor`（`limit` 取 1–200，默认 30）。游标只对同一版本、同一文档、同一过滤条件有效。

## 6. 浏览图谱（开启后）

版本 `graph_search=true` 时，打开**图谱**页签，或调用：

```text
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/graph?q=deploy&limit=50
```

节点是抽取出的实体；每条边的 `evidence` 引用回原始分块。分页时把 `next_cursor`
作为 `cursor` 传入。返回 `capability=false` 且列表为空，表示该版本不提供图检索，
而不是"没有关系"。

## 7. 不停服更新

每次变更都基于生效清单的副本构建新候选版本：

| 操作 | 界面 | API |
| ---- | ---- | --- |
| 添加文档 | **添加文档** | `POST .../{kb_id}/documents` |
| 删除文档 | 文档行上的删除 | `DELETE .../{kb_id}/documents/{doc_id}` |
| 按当前策略重建 | **重新索引** | `POST .../{kb_id}/builds` |
| 重试失败的候选 | **重试** | `POST .../{kb_id}/builds/{build_id}/retry` |
| 取消运行中的候选 | **取消** | `POST .../{kb_id}/builds/{build_id}/cancel` |

候选版本校验通过并原子发布之前，读者一直用旧的生效版本。每个知识库同一时间只能有一个
活跃的候选构建；并发的重复请求会落到已有那个构建上。重新索引会复用已提取的文本，
所以给已有知识库开向量或 GraphRAG，保存策略后点**重新索引**即可。删除文档只是把它从
下一个清单里去掉，历史版本里仍然有它。

## 8. 主动升级会话

发布新版本不会改变已有会话。在会话上下文面板选**升级上下文**并确认目标版本，或调用：

```text
GET  /api/sessions/{session_id}/resource-bindings/knowledge_base/available-versions
POST /api/sessions/{session_id}/resource-bindings/knowledge_base/upgrade
     {"target_version_id": "..."}
```

旧绑定保留在历史中，之前的回答和引用仍然可以复现。排查或审计类流程里，继续用旧版本
往往才是对的。

## 9. 保留策略

旧版本会一直保留，直到在运维策略**资源留存**分组中开启版本 GC
（`resource_gc.knowledge_base.enabled`，默认 `false`；`retention_count` 10、
`retention_min_days` 30、`batch_size` 50）。GC 永远不会删除生效版本、运行中的候选版本，
以及仍被当前或历史会话绑定引用的版本。删除整个知识库会把它移入**回收站**，可恢复或彻底清除。

## 检查清单

- 构建前在策略里开好可选能力，或开启后重新索引。
- 只查询已发布的 `ready`/`degraded` 版本；看 `capabilities` 和 `degraded_reasons`，
  不要只看知识库状态。
- 使用带版本的引用路由；会话显式升级。
- 保留要求没定之前不要开 GC。

## 下一步

- [教程 3：MCP 集成](03-mcp-integrations.zh-CN.md)
- [知识库架构](../architecture/knowledge-base.zh-CN.md)
