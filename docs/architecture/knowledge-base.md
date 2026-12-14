# Knowledge Base

[中文](knowledge-base.zh-CN.md)

A knowledge base is an owner-scoped document collection that Ask and Agent Runs can
retrieve from with citations. Its readable content is always an **immutable published
version**: adding, removing or reindexing documents never edits the live index. Each
change builds a candidate version in a durable `kb_ingest` Run, validates it, and swaps
`knowledge_bases.active_version_id` in one transaction. Sessions pin the exact version
they read, so publishing a newer version never changes an existing conversation.

The same chapter covers long-term memory, which shares the embedding path but has no
versioning.

## Data model

| Concept | Table | Role |
| --- | --- | --- |
| Knowledge base | `knowledge_bases` | Owner-scoped resource; `active_version_id`, display counters, `settings`, soft-delete `deleted_at`. |
| Version | `knowledge_base_versions` | Candidate or published snapshot: `parent_version_id`, `build_id`, `request_key`, `state`, frozen `embedding_space`, `capabilities`, `degraded_reasons`, `metrics`, `published_at`. A partial unique index allows at most one `building` version per knowledge base. |
| Logical document | `knowledge_documents` | Stable document identity (`source_type`, `source_ref`, `file_id`). |
| Document revision | `knowledge_document_revisions` | Immutable `source_digest`, durable `parsed_blocks`, `page_count`, processing state. |
| Manifest | `knowledge_base_version_documents` | Ordered `(version_id, document_id, document_revision_id)` closure with per-entry state. |
| Chunks | `knowledge_chunks` | Parent and child chunks with `content_tsv` and optional 1536-d `embedding` (pgvector HNSW, cosine). |
| Graph | `knowledge_entities`, `knowledge_relations`, `knowledge_entity_refs` | GraphRAG nodes, edges with evidence chunk, entity-to-document refs. |
| Session binding | `session_resource_bindings` | Version a session reads; one `is_current` row per session and resource, history kept. |
| Retention pin | `resource_pins` | Keeps a fixed version (or artifact/file/content) alive for an owner such as an evaluation archive. |

Every chunk and graph row carries both `kb_id` and `version_id`; derived rows are never
shared across versions. Domain types live in `api/app/domain/models/knowledge_base.py`
and `api/app/domain/models/knowledge_version.py`.

## Build pipeline

![Knowledge-base candidate build](../assets/diagrams/knowledge-ingestion-funnel.png)

**Admission.** `KnowledgeBaseService` (`api/app/application/services/knowledge_base_service.py`)
turns a mutation into a candidate through `KnowledgeVersionBuilder`
(`api/app/domain/services/knowledge_base/version_builder.py`): it locks the knowledge
base, creates one `building` version whose parent is the current active version, copies
the parent manifest and applies the additions or removals. Unchanged sources reuse their
revision by identity; changed bytes produce a new revision. The same transaction admits a
`kb_ingest` Run (`RunFamily.KB_INGEST`, idempotency key `resource-build:<build_id>`). When
the frozen policy has `knowledge_base.vector_enabled`, admission resolves the
`embedding` binding on the caller's unit of work and freezes its
`EmbeddingSpaceDescriptor` on the version; the build later refuses to embed in any other
space (`EMBEDDING_SPACE_MISMATCH`).

**Sources.** `POST /documents` accepts `file_ids` (source type `upload`, or `zip` for
`.zip` archives) or `urls` with source type `web`, `confluence` or `feishu`. URLs must be
public (`validate_public_url`). `HttpWebDocumentGateway`
(`api/app/infrastructure/external/knowledge/web_connector.py`) fetches them at request
time with safe redirects (ports 80/443 only) under the Operations Policy `source_access`
allow/deny lists; the fetched content digest becomes the revision's `source_digest`.

**Execution.** `KnowledgeBuildActivityHandler`
(`api/app/application/execution/activities/resource_build.py`) runs the pipeline in
`KBIngestionRunner.run_build` (`api/app/domain/services/knowledge_base/ingestion_runner.py`)
and reports fenced off-stream progress. The runner emits step events for `parse`,
`chunk` (which also embeds), `keyword_index` and, when enabled, `graph`; the percentage is
computed against the handler's fixed phase list (`parse`, `chunk`, `keyword_index`,
`vector_index`, `graph`, `validate`, `publish`). Before running, the runner checks that
the version's frozen embedding space matches the Activity input, otherwise the build
fails with `EMBEDDING_SPACE_MISMATCH`. GraphRAG and OCR use the caller's chat binding; if
it cannot be resolved they degrade instead of failing the build, and OCR additionally
requires `capabilities.vision`.

1. **Parse.** Revisions that already hold `parsed_blocks` are reused. Others are parsed
   by `api/app/domain/services/knowledge_base/parsers.py` (PDF via PyMuPDF with pypdf
   fallback, DOCX, PPTX, XLSX/XLSM, Markdown/text/CSV/JSON, anything else as text) up to
   `document.max_pages`; bytes beyond `document.max_bytes` are truncated with a warning. When `ocr.mode` is not `off` and a PDF
   yields fewer than 32 characters, pages are rendered and sent to the vision model
   (`ocr_service.py`, up to `ocr.max_pages`). A document that yields no text fails;
   if every document fails the candidate fails with `DOCUMENT_PARSE_FAILED`.
2. **Chunk and embed.** `KBChunker` builds parent chunks (`chunk.parent_max_chars`) and
   child chunks (`child_max_chars`, `overlap`), and embeds children through
   `KBVectorService` when vectors are enabled. Any child without a vector marks the
   version as not vector-searchable. A chunking error fails the candidate.
3. **Keyword index.** Candidate chunks are written with a jieba-segmented `content_tsv`
   (`zh_tokenizer.py`). This stage is mandatory.
4. **Graph (optional).** `GraphBuilder` extracts entities and relations from parent
   chunks with the chat model, bounded by `graphrag.max_parent_chunks_per_doc`,
   `max_chunks`, `max_llm_calls`, `max_tokens`, `concurrency` and a durable
   `deadline_seconds`. Cursor, counters and the deadline are checkpointed into the
   version `metrics`, so a resumed Activity continues the same budget.
5. **Validate and publish.** Committed index metrics must show at least one indexed
   document and child chunk, and indexed plus failed documents must equal the manifest.
   `publish_candidate` then compares `expected_active_version_id` with the current
   pointer and, in the same unit of work, sets the version state, capabilities, reasons
   and metrics, swaps the pointer, and updates document and knowledge-base projections.
   A lost compare-and-swap fails the candidate.

### Outcomes

| Event | Candidate | Active version |
| --- | --- | --- |
| Every document fails to parse | `failed` (`DOCUMENT_PARSE_FAILED`) | unchanged |
| Some documents fail to parse | published `degraded`, `DOCUMENT_PARTIAL` | advances |
| Chunking, keyword index, closure validation or CAS fails | `failed` | unchanged |
| Frozen embedding space mismatch, or `verified_only` revision policy | `failed` (`EMBEDDING_SPACE_MISMATCH` / `EMBEDDING_REVISION_UNVERIFIED`) | unchanged |
| Vectors enabled but not all children embedded | published `degraded`, `EMBEDDING_UNAVAILABLE`, `vector_search=false` | advances |
| Graph budget, deadline or cap reached | published `degraded`, `GRAPH_PARTIAL` | advances |
| Graph extraction or persistence fails, or no chat model | published `degraded`, `GRAPH_UNAVAILABLE` | advances |
| Run cancelled | `failed`; Run `cancelled` | unchanged |

A keyword-only build with vectors and graph disabled publishes `ready` with
`vector_search=false` and `graph_search=false` and no reasons. Version capabilities are
always `keyword_search`, `vector_search`, `graph_search`.

## States

![Version and revision states](../assets/diagrams/knowledge-version-lifecycle.png)

`KnowledgeVersionState` is `building`, `ready`, `degraded` or `failed`; only `ready` and
`degraded` versions with `published_at` are readable. `DocumentRevisionState` is
`uploaded`, `parsing`, `parsed`, `indexing`, `indexed` or `failed`. `parsed` only means
extraction succeeded; a revision is retrievable only when it is `indexed` inside a
published version. The Run itself uses the kernel statuses (`new`, `queued`, `running`,
`waiting`, `completed`, `failed`, `cancelled`); version state is product state, not a
second lifecycle.

## Retrieval

`KnowledgeRetriever` (`api/app/domain/services/knowledge_base/retriever.py`) always
receives an explicit `version_id`:

1. **Keyword.** The query is segmented and stripped of stopwords; PostgreSQL ranks child
   chunks with `ts_rank` over `plainto_tsquery('simple', …)`, preferring chunks that
   match more distinct terms (`bm25_top_k`, default 20).
2. **Vector.** Only when the policy enables vectors and the version has
   `vector_search`: the query is embedded in the version's frozen space and matched by
   cosine distance (`vector_top_k`, default 20). Embedding or SQL errors fall back to
   keyword-only with reason `EMBEDDING_UNAVAILABLE`; a space mismatch with the current
   embedding binding raises `EMBEDDING_SPACE_MISMATCH` instead.
3. **Fusion.** Reciprocal rank fusion with `rrf_k` (default 60).
4. **Graph expansion.** When enabled and the version has `graph_search`, parent chunks
   of the hits seed related chunks through relations; a failure drops graph search for
   this query (`GRAPH_UNAVAILABLE`).
5. **Parents.** Parent chunks are attached to the candidates.
6. **Rerank.** When `rerank.enabled` and a chat model is available, the model reorders
   candidates within `rerank.timeout_seconds` (default 30); errors keep the fused order.
   At most `min(limit, final_top_k)` (default 8) results return.

Each result and graph evidence carries a `KnowledgeCitation`
(`knowledge_base_id`, `version_id`, `document_revision_id`, `doc_id`, `page_no`,
`chunk_id`). Source expansion reads
`GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content`
with `page`, `cursor` and `limit`; cursors are bound to that version and document.

## Session binding and pins

`POST /api/knowledge-bases/{kb_id}/sessions` (mode `ask` or `agent`, optional
`knowledge_base_version_id`), `POST /api/sessions` with `knowledge_base_id` (mode defaults
to `ask`) and scheduled Agent jobs validate the version through
`ResourceGuardService` and write a `session_resource_bindings` row in the same
transaction as the session. Runners re-authorize the binding and pass the same
`version_id` to retrieval; missing, foreign, building, failed or unpublished bindings
fail closed. `POST /api/sessions/{id}/resource-bindings/knowledge_base/upgrade`
creates a new current binding and keeps the old one as history.

`resource_pins` (`api/app/infrastructure/repositories/db_resource_pin_repository.py`)
retain a fixed version for an owner (for example an evaluation archive). Pins are never
an authorization grant: the resource is re-resolved in the caller's scope on use.

## Version garbage collection

`ResourceVersionGCService` (`api/app/application/services/resource_version_gc_service.py`)
is opt-in through the Operations Policy:

```yaml
resource_gc:
  knowledge_base:
    enabled: false
    retention_count: 10      # newest versions per knowledge base always kept
    retention_min_days: 30   # younger versions always kept
    batch_size: 50           # 1-500 versions per tick
```

The scheduler leader tick runs it under its own renewed Redis lease
(`scheduler:knowledge-version-gc`). A version is collectible only if it is outside the
retention rank and age, not the active version, not referenced by any session binding
(including history), not pinned, and not `building`. Each candidate is re-checked under
`FOR UPDATE` locks on the knowledge base and version before its closure (graph, chunks,
manifest, unreferenced revisions and documents) is deleted
(`api/app/infrastructure/repositories/version_gc_base.py`).

## Long-term memory

`MemoryService` (`api/app/application/services/memory_service.py`) stores
`memory_entries` with `scope` (`global` / `session`), `source` (`manual`,
`auto_extracted`, `tool_save`), tags and usage counters. When the Execution Policy
`memory.vector_enabled` is true (default `false`), entries and queries are embedded through the
`embedding` binding and stored with their `embedding_space_digest`; recall combines
recency-decay ranking with vector search in the same space. `memory.recall_mode` is
`always`, `on_demand` (only when the Run asks) or `off`; `recall_limit` defaults to 20.

## API reference

Under `/api/knowledge-bases` (authenticated workspace scope):

| Method and path | Purpose |
| --- | --- |
| `POST /`, `GET /`, `GET /{kb_id}` | Create, list, read. |
| `DELETE /{kb_id}`, `GET /deleted`, `POST /{kb_id}/restore`, `DELETE /{kb_id}/purge` | Recycle bin: soft delete, list, restore, permanent purge. |
| `POST /{kb_id}/documents` | Add sources (`file_ids` or `urls`, `source_type`); starts a candidate build. |
| `GET /{kb_id}/documents`, `DELETE /{kb_id}/documents/{doc_id}` | List documents; remove one through a new candidate. |
| `GET /{kb_id}/versions`, `GET /{kb_id}/versions/{version_id}` | Versions with capabilities, reasons and build status. |
| `POST /{kb_id}/builds` | Reindex: new candidate from the active manifest. |
| `POST /{kb_id}/builds/{build_id}/retry`, `.../cancel` | Retry a failed candidate (new candidate from its manifest) or cancel its Run. |
| `GET /{kb_id}/versions/{version_id}/graph` | Graph page (`q`, `cursor`, `limit` ≤ 100); `capability=false` with empty data when unavailable. |
| `GET /{kb_id}/versions/{version_id}/documents/{doc_id}/content` | Versioned source viewer. |
| `GET /{kb_id}/ingest` | SSE stream of public Run events of the current building candidate. |
| `POST /{kb_id}/sessions` | Create an Ask or Agent session bound to a version. |

Memory: `GET|POST /api/memories`, `GET|PUT|DELETE /api/memories/{entry_id}`.
Session bindings: `GET /api/sessions/{id}/resource-bindings`,
`POST .../{resource_kind}/upgrade`, `GET .../{resource_kind}/available-versions`.

## Configuration

Execution Policy `knowledge_base` (`api/app/domain/runtime_policy/execution.py`); the
initial seed sets `vector_enabled=false`, `rerank.enabled=false`,
`graphrag.enabled=false`, `ocr.mode=off`:

| Field | Default (schema) |
| --- | --- |
| `vector_enabled` | `true` (seed `false`) |
| `chunk.parent_max_chars` / `child_max_chars` / `overlap` | 2000 / 400 / 50 |
| `retrieval.vector_top_k` / `bm25_top_k` / `rrf_k` / `final_top_k` | 20 / 20 / 60 / 8 |
| `rerank.enabled` / `timeout_seconds` | `true` (seed `false`) / 30 |
| `graphrag.enabled` | `true` (seed `false`) |
| `graphrag.max_parent_chunks_per_doc` / `max_chunks` / `max_llm_calls` / `max_tokens` | 200 / 10000 / 10000 / 1000000 |
| `graphrag.concurrency` / `deadline_seconds` | 3 / 300 |
| `ocr.mode` / `max_pages` | `vision_llm` (seed `off`) / 50 |
| `document.max_bytes` / `max_pages` | 50 MiB / 1000 |

`ocr.mode=rapidocr` is accepted by the schema but no RapidOCR engine is implemented; the
build treats it like `vision_llm`. A knowledge base `settings.embedding_revision_policy`
of `verified_only` currently rejects every vector build, because no adapter can verify an
immutable embedding revision; keep the default `allow_unverified`.

## Operations

- Enabling vectors, GraphRAG or OCR affects new builds only. Run
  `POST /builds` to reindex; parsed text is reused, so enabling OCR later does not
  re-extract already parsed revisions.
- Changing the embedding binding makes old versions fail vector queries with
  `EMBEDDING_SPACE_MISMATCH`; rebuild to re-embed.
- Soft-deleted knowledge bases are purged after `RECYCLE_BIN_RETENTION_DAYS` (default 30,
  `0` disables) by the scheduler leader tick; see
  [automation and artifacts](automation-artifacts.md).
- The walk-through is in the [knowledge tutorial](../tutorials/02-internal-knowledge-base.md);
  model setup is in [inference](inference.md).
