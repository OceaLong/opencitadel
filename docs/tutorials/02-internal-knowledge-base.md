# Tutorial 2: Build and Use an Internal Knowledge Base

[中文](02-internal-knowledge-base.zh-CN.md)

This tutorial builds a document knowledge base, watches its first version
publish, asks version-pinned questions with citations, and then updates the
content without interrupting readers. Every change to a knowledge base produces
a new immutable **version**; sessions bind to one published version and keep it
until you upgrade them. The mechanism is described in
[knowledge base](../architecture/knowledge-base.md).

Prerequisites: a running installation with a Chat binding
([Tutorial 1](01-self-host-10-minutes.md)). Indexing text documents needs no
model at all; Ask and Agent answers need the chat model.

## 1. Decide which capabilities to enable

Knowledge-base processing follows the system **Execution policy**, group
**Knowledge base** (account menu → **System settings** → **Runtime policy**,
administrators only; auditors see it read-only). A new installation starts in
basic mode:

| Field | New installation | Needs | Takes effect |
| ----- | ---------------- | ----- | ------------ |
| `knowledge_base.vector_enabled` | `false` | Embedding binding to a model with 1536 dimensions | New builds; re-index existing libraries |
| `knowledge_base.rerank.enabled` | `false` | The task's chat model (no separate Rerank binding) | Subsequent Ask/Agent runs |
| `knowledge_base.graphrag.enabled` | `false` | Chat binding | New builds; re-index existing libraries |
| `knowledge_base.ocr.mode` | `off` | `vision_llm`: Chat binding to a model with multimodal enabled | Parsing of new or failed document revisions |

`ocr.mode` also accepts `rapidocr`, which is reserved and not implemented.
Keyword search (BM25) is always on. Other knobs in the same group:
`chunk.parent_max_chars` (2000), `chunk.child_max_chars` (400), `chunk.overlap`
(50), `retrieval.final_top_k` (8), `document.max_bytes` (50 MiB),
`document.max_pages` (1000), `ocr.max_pages` (50), and GraphRAG budgets (`max_chunks`,
`max_llm_calls`, `max_tokens`, `deadline_seconds`, `concurrency`).

Saving the form activates a new policy revision. Upgraded installations keep
their existing revisions; the basic-mode values above only seed a fresh
database.

> With `vector_enabled=true` but no effective Embedding binding, starting a
> build is rejected with a conflict ("binding not configured") instead of
> producing a degraded version. Configure the binding first.

To enable vector search, for example: in **Inference**, add an `embedding`
model (dimensions `1536`) under an endpoint, bind **Embedding** to it, then in
**Runtime policy** switch on "Vector indexing enabled" and click **Save
execution policy**.

## 2. Create the knowledge base

Open **Knowledge** in the left navigation (route `/knowledge`) and click **New
knowledge base**. The library belongs to the current workspace (personal or
team). Right after creation it has no published version yet; it cannot be
queried until the first build publishes.

API equivalent:

```text
POST /api/knowledge-bases            {"name": "Engineering Handbook"}
```

## 3. Add documents

Click **Add document**:

- **Files**: PDF, Office, Markdown or text files; a ZIP upload is treated as an
  archive source.
- **Web**: a page URL. URLs are checked against the Operations policy group
  **Source access** (`source_access.url_allowlist` / `url_denylist`); private
  and metadata addresses are refused, and only ports 80/443 are allowed.

Click **Add & index**. The server downloads each source, records a content
digest, creates an immutable document revision, and starts a build of a
**candidate version**. The currently active version is untouched.

API equivalent (files are uploaded first through `POST /api/files`):

```text
POST /api/knowledge-bases/{kb_id}/documents
{"file_ids": ["..."], "source_type": "upload"}
{"urls": ["https://..."], "source_type": "web"}
```

`source_type` is `upload` or `zip` for files and `web`, `confluence` or
`feishu` for URLs.

## 4. Watch the build

The library card shows the active version and the running candidate as
`{state} · {phase} · {progress}%`; **View build** opens its details. The same
data is available from:

```text
GET /api/knowledge-bases/{kb_id}/versions
GET /api/knowledge-bases/{kb_id}/versions/{version_id}
GET /api/knowledge-bases/{kb_id}/ingest          (SSE progress stream)
```

A version ends in one of these states:

| State | Meaning |
| ----- | ------- |
| `building` | Candidate in progress; not usable by Ask or Agent |
| `ready` | Published with every enabled capability |
| `degraded` | Published, but `degraded_reasons` lists what is missing |
| `failed` | Not published; the previous active version stays in service |

Each published version reports `capabilities` (`keyword_search`,
`vector_search`, `graph_search`). A basic-mode build is `ready` with only
`keyword_search=true`; capabilities you did not enable do not degrade a build.
Degradation reasons you may see:

- `DOCUMENT_PARTIAL`: some documents failed to parse; the indexed ones are
  searchable.
- `EMBEDDING_UNAVAILABLE`: vectors were enabled but could not be built; keyword
  search still works.
- `GRAPH_PARTIAL`: graph extraction stopped at a GraphRAG budget, deadline or
  per-document cap.
- `GRAPH_UNAVAILABLE`: graph extraction failed; graph search is off for this
  version.

If every document fails, or a mandatory stage fails, the candidate is `failed`.
Do not treat the document count or `ready_doc_count` as "ready to query"; only a
published `ready` or `degraded` version is.

## 5. Ask with citations

On the library card click **Ask** (focused Q&A with read-only knowledge tools)
or **Agent** (full tool-using task). Both create a session bound to one concrete
published version; the session context panel shows it under **Current resource
versions**.

```text
POST /api/knowledge-bases/{kb_id}/sessions
{"mode": "ask", "knowledge_base_version_id": null}
```

Omitting `knowledge_base_version_id` binds the current active version. The
agent retrieves with `kb_search` (plus `graph_search` when the version has graph
capability) and reads sources with `get_document`.

Each citation identifies the exact evidence:
`(version_id, document_revision_id, doc_id, page_no, chunk_id)`; `page_no` is
empty for sources without pages. Opening a citation reads the pinned revision:

```text
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content?page=3
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/documents/{doc_id}/content?cursor=...
```

The response carries `document_revision_id`, ordered `items`, `total`,
`truncated` and `next_cursor` (`limit` 1–200, default 30). A cursor is valid only
for the same version, document and filter.

## 6. Explore the graph (when enabled)

For a version with `graph_search=true`, open the **Graph** tab, or:

```text
GET /api/knowledge-bases/{kb_id}/versions/{version_id}/graph?q=deploy&limit=50
```

Nodes are extracted entities; each edge carries `evidence` citations back to
source chunks. Pass `next_cursor` as `cursor` to page. A response with
`capability=false` and empty lists means graph search is unavailable for that
version, not that no relations exist.

## 7. Update without downtime

Every mutation builds a new candidate from a copy of the active manifest:

| Action | UI | API |
| ------ | -- | --- |
| Add documents | **Add document** | `POST .../{kb_id}/documents` |
| Remove a document | delete on the document row | `DELETE .../{kb_id}/documents/{doc_id}` |
| Rebuild with current policy | **Re-index** | `POST .../{kb_id}/builds` |
| Retry a failed candidate | **Retry** | `POST .../{kb_id}/builds/{build_id}/retry` |
| Cancel a running candidate | **Cancel** | `POST .../{kb_id}/builds/{build_id}/cancel` |

Readers keep using the old active version until the candidate validates and
publishes atomically. Only one candidate build can be active per knowledge base;
a concurrent duplicate request resolves to the existing build. Re-index reuses
already extracted text, so enabling vectors or GraphRAG on an existing library
is a matter of **Re-index** after saving the policy. Removing a document only
drops it from the next manifest; historical versions still contain it.

## 8. Upgrade a session deliberately

Publishing a newer version does not change existing sessions. In the session
context panel choose **Upgrade context** and confirm the target version, or:

```text
GET  /api/sessions/{session_id}/resource-bindings/knowledge_base/available-versions
POST /api/sessions/{session_id}/resource-bindings/knowledge_base/upgrade
     {"target_version_id": "..."}
```

The old binding stays in history, so earlier answers and their citations remain
reproducible. For investigations or audited workflows, keeping the old version
can be the right choice.

## 9. Retention

Old versions are kept until version GC is enabled in the Operations policy
group **Resource retention** (`resource_gc.knowledge_base.enabled`, default
`false`; `retention_count` 10, `retention_min_days` 30, `batch_size` 50). GC
never removes the active version, a running candidate, or any version still
referenced by a current or historical session binding. Deleting a whole
knowledge base moves it to the **Recycle bin**, from where it can be restored
or purged.

## Checklist

- Enable optional capabilities in the policy before building, or re-index
  afterwards.
- Query only published `ready`/`degraded` versions; read `capabilities` and
  `degraded_reasons`, not just the library status.
- Use versioned citation routes; upgrade sessions explicitly.
- Keep GC off until retention requirements are decided.

## Next

- [Tutorial 3: MCP integrations](03-mcp-integrations.md)
- [Knowledge base architecture](../architecture/knowledge-base.md)
