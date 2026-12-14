# Inference

[中文](inference.zh-CN.md)

The inference control plane is the single place where OpenCitadel learns how to reach a
language or embedding model. Every chat call (Ask and Agent Runs, knowledge-base GraphRAG
and OCR, reranking, probes) and every embedding call (knowledge-base vectors, memory
vectors) resolves a configured model through it. There is no environment-key fallback,
no implicit default model and no second credential path for vectors: when a selection
cannot be resolved or authorized, the call fails closed with a stable `inference.errors.*`
key.

The same module also owns the provider adapters, the per-call resilience layer (retries,
Redis circuit breaker, guarded fallback), Anthropic thinking compatibility, the embedding
space identity used by vector indexes, and the legacy session token ledger.

## Resource model

![Inference ownership](../assets/diagrams/inference-ownership.png)

Three explicit resources, defined in `api/app/domain/models/inference.py` and stored in
`inference_endpoints`, `inference_models` and `inference_bindings`:

| Resource | Owns | Notes |
| --- | --- | --- |
| `InferenceEndpoint` | `display_name`, `provider`, `base_url`, encrypted `credential`, `visibility` (`global` / `private`), owner scope | `base_url` must pass the outbound URL policy (`resolve_outbound_url`, allowed ports, private-host allowlist). Visibility cannot be changed after creation. |
| `InferenceModel` | `endpoint_id`, `display_name`, `model_name`, `kind` (`chat` / `embedding`), typed `settings`, `capabilities`, `extra_params`, input/output price per million tokens | `settings.kind` must equal `kind`; embedding models cannot declare chat capabilities. |
| `InferenceBinding` | `purpose` (`chat` / `embedding` / `rerank`) and `model_id` for one scope | Unique on `(scope_type, scope_key, purpose)`; `scope_type` is `global`, `user` or `team`. |

Deletion is ordered: an endpoint that still has models returns
`inference.errors.endpointInUse`, and a model referenced by any binding returns
`inference.errors.modelInUse` (the foreign key is `RESTRICT`).

### Typed settings and capabilities

`ChatModelSettings`: `temperature` (0–2, default 0.7), `max_output_tokens` (default
8192), optional `thinking_mode` (`adaptive` or `budget`) and `thinking_budget_tokens`
(required exactly for `budget`, at least 1024 and below `max_output_tokens`).

`EmbeddingModelSettings`: `dimensions` is fixed to the platform value
`PLATFORM_EMBEDDING_DIMENSIONS = 1536`; `max_batch_size` 1–2048 (default 64).

`InferenceCapabilities` (chat only): `vision`, `vision_with_tools`, `audio`, `video`,
`image_generation`, image limits (`max_image_bytes` 5 MiB, `max_images_per_request` 8,
`max_video_frames` 8, `image_encoding` `data_url` / `url`), `structured_output`
(`auto` / `json_schema` / `json_object` / `none`) and `reasoning_passthrough`. The last one
declares that the adapter replays signed provider reasoning unchanged; it is serialized
only when true so that existing digests stay stable.

### Scopes and permissions

Routes in `api/app/interfaces/endpoints/inference_routes.py` enforce:

- Only a platform admin may create, edit or delete `global` endpoints and models. For
  any other caller the route forces `visibility=private` and binds the resource to the
  caller (and team, in a team workspace).
- Global bindings require platform admin; team bindings require team `OWNER` or `ADMIN`;
  personal bindings belong to the caller. Auditors cannot write (`require_non_auditor`).
- A model and its endpoint must both be visible in the active `OwnerScope`.

### Resolution

`InferenceBindingRepository.get_effective_binding` returns the binding of the exact
scope, otherwise the global binding. On top of that:

1. `InferenceModelService.resolve_chat(model_id)` uses an explicitly selected model when
   one is given (it must be `chat`), otherwise the effective `chat` binding.
2. `InferenceBindingService.resolve(purpose)` checks purpose/kind compatibility (`chat`
   and `rerank` need a chat model, `embedding` needs an embedding model).
3. A missing `rerank` binding falls back to the `chat` binding.
4. The endpoint must be invokable: providers that require a credential fail with
   `inference.errors.credentialRequired` when it is empty.

Knowledge-base reranking in Agent/Ask Runs does not read the `rerank` binding: it uses
the Run's selected chat model, else the chat binding (`_rerank_llm` in
`api/app/application/execution/agent_tool_catalog.py`). The `rerank` purpose is still
validated and projected by the capability API.

## Providers and adapters

`api/app/infrastructure/external/inference/registry.py` is the single provider table:

| Provider | Kinds | Credential | Default base URL | Chat adapter |
| --- | --- | --- | --- | --- |
| `openai` | chat, embedding | required | `https://api.openai.com/v1` | `OpenAILLM` |
| `azure` | chat, embedding | required | (none) | `OpenAILLM` |
| `ollama` | chat, embedding | optional | `http://localhost:11434/v1` | `OpenAILLM` |
| `anthropic` | chat | required | `https://api.anthropic.com` | `AnthropicLLM` |
| `gemini` | chat | required | `https://generativelanguage.googleapis.com` | `GeminiLLM` |

Embeddings for all embedding-capable providers use `OpenAICompatibleEmbedding`
(`api/app/infrastructure/external/inference/embedding.py`). Unsupported provider/kind
pairs are rejected before persistence (`inference.errors.unsupportedProviderKind`).

Every adapter send goes through `api/app/infrastructure/external/llm/dispatch.py`:
it requires an active Activity lease, takes exactly one dispatch-guard permit per
physical send (budget and storage admission), can serve the request from a replay
cassette, and records a redacted response shape (`response_capture.py`: text, tool calls,
finish reason, response model; reasoning reduced to a digest). Conclusive native
rejections from the provider's own host (for example HTTP 400/401/403/404/429 from
`api.openai.com`) release physical occupancy; timeouts and server errors stay "unknown".

## Credentials

Endpoint credentials are encrypted by `ApiKeyCipher`
(`api/app/infrastructure/security/api_key_cipher.py`) into a versioned envelope
`v2.<key_id>.<fernet token>`; the column `credential_encryption` records `fernet_v2`.
The Fernet key is derived as `sha256(API_KEY_SECRET)`; `API_KEY_SECRET_ID` (default
`primary`) names the current key and `API_KEY_PREVIOUS_SECRETS` maps older key ids to
their secrets so existing rows still decrypt during a rotation. Production refuses an
empty key id.

API responses never contain the credential: they carry `credential_configured`. An
update with a blank credential keeps the stored value. The same cipher protects
scheduled-job webhook secrets and secret-looking inline values of MCP/A2A records
(`url`, `headers`, `env`). Integration secrets referenced by `secret://` use the separate `SECRETS_KEK`
scheme (see [security](security.md)).

## Capabilities and status

`GET /api/capabilities` (`CapabilityService`) projects owner-scoped availability with the
states `available`, `degraded`, `not_configured`, `disabled` and `denied` plus a stable
`reason_key`. For inference:

- `chat` resolves the chat binding; A2A mirrors the chat state.
- `embedding` is `disabled` (`allVectorConsumersDisabled`) unless the active Execution
  Policy enables `memory.vector_enabled` or `knowledge_base.vector_enabled`.
- `rerank` is `disabled` unless `knowledge_base.rerank.enabled`.
- A resolution error becomes `not_configured` (conflict) or `degraded` (other errors).

`GET /api/inference/status` adds the circuit-breaker state of every resolvable chat
model and process metrics (`multimodal_requests`, `multimodal_fallbacks`,
`resilience_events`). The UI surfaces both in **Settings → Inference**
(`ui/src/components/settings/inference-settings.tsx`).

## Call path and resilience

![Chat model call path](../assets/diagrams/inference-call-path.png)

Chat clients are created by `create_resilient_llm` and wrapped in `ResilientLLMClient`
(`api/app/infrastructure/external/llm/resilient_llm.py`). It is the only retry authority
inside one Activity invocation; the execution kernel's durable Activity retry is a
separate, recorded workflow decision and never shares its counter (see
[execution kernel](execution-kernel.md)).

Configuration lives in the Run's frozen Execution Policy, section `model_resilience`
(`ModelResiliencePolicy` in `api/app/domain/runtime_policy/execution.py`):

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Breaker on/off (off: every request allowed, nothing recorded). |
| `max_attempts_per_call` | 3 (1–10) | Attempts per candidate. |
| `max_call_budget_seconds` | 120 (≤600) | Wall clock budget; no new attempt after it. |
| `fallback_enabled` | `false` | Move to the next candidate on retriable errors. |
| `allow_cross_provider_fallback` | `false` | Ordinary fallback may leave the provider. |
| `fallback_on_quota_exceeded` | `true` | Quota exhaustion moves to the next candidate. |
| `allow_cross_provider_fallback_on_quota` | `true` | Quota fallback may leave the provider. |
| `breaker_window_seconds` | 60 | Sliding error window. |
| `breaker_error_threshold` | 5 | Errors in the window that open the circuit. |
| `breaker_open_ttl_seconds` | 60 | Open duration. |
| `breaker_halfopen_probe_timeout_seconds` | 10 | Probe slot TTL after the open period. |
| `fast_fail_on_open_circuit` | `true` | Skip a candidate whose circuit is open. |

**Candidate chain.** `ordered_candidates` (`api/app/domain/models/inference_candidates.py`)
returns the primary model, then same-provider candidates, then cross-provider candidates
when either cross-provider flag applies to an enabled fallback mode. Candidates come from
`list_resolved_chat_models` in the same scope and must have an invokable credential; a
request that carries images only accepts candidates with `capabilities.vision`. Prepared
context dispatch can replace this with a frozen candidate proof
(`current_candidate_authority`).

**Attempts.** Per candidate, errors are classified by `api/app/domain/utils/llm_retry.py`:
quota markers (`insufficient_quota`, `exceeded your current quota`, …) mark the candidate
exhausted and move on when quota fallback is on; retriable errors (429, 5xx, timeouts,
connection resets, "overloaded") back off `min(2^(n-1), 8)` seconds and retry; anything
else fails immediately. After a candidate is exhausted, the client advances only if the
error is quota-eligible with quota fallback on, or retriable with any fallback mode on.
`AnthropicMessageOrderError` (a request-shape fault) is re-raised without retry or
fallback.

**Streaming.** Before the first chunk, streaming follows the same rules, and an image
request that fails with a retriable multimodal error is retried once with images
stripped to text. After the first chunk the candidate is fixed: a transport drop or a
5xx/429 may be retried on the same candidate (the consumer receives a
`{"stream_reset": true}` chunk and discards partial output) while the call budget allows;
otherwise the call raises `StreamInterrupted(after_first_chunk=True)`.

**Circuit breaker.** `LLMCircuitBreaker`
(`api/app/infrastructure/external/llm/circuit_breaker.py`) keeps per-model state in
Redis (`cb:errors:<model_id>` sorted set, `cb:open_until:<model_id>`,
`cb:probe:<model_id>`) updated by Lua scripts. Only infrastructure-like errors count
(retriable and not 400/422/validation/context-length/content-filter). After the open TTL
one caller wins the `SET NX` probe slot (half-open); success clears all keys. Redis
errors fail open. The breaker never completes or cancels a Run.

**Failure codes.** When the chain is exhausted the client raises `ModelUnavailableError`
with a code from `api/app/domain/models/error_codes.py`: `MODEL_NOT_CONFIGURED`,
`MODEL_RATE_LIMITED`, `MODEL_TIMEOUT`, `MODEL_QUOTA_EXCEEDED`, `MODEL_INVALID_REQUEST`,
`MODEL_UNAVAILABLE` or `INFRASTRUCTURE_FAILED`. Provider error bodies are not copied into
public events.

## Thinking and reasoning

Thinking is configured per chat model (`thinking_mode`, `thinking_budget_tokens`) and
switched on per session. `api/app/domain/models/thinking_compat.py` decides what an
Anthropic call actually sends:

| Model family (from the name) | Accepted shapes |
| --- | --- |
| Fable, Mythos, Opus ≥ 4.7, Sonnet ≥ 5, Haiku ≥ 5.5 (any version ≥ 4.7) | adaptive only |
| Opus 4.6, Sonnet 4.6 | adaptive or budget |
| Claude 4.0–4.5 and 3.7 | budget only |
| Other Claude 3.x | none |
| Unparseable names, proxies, aliases | unknown (sent as configured) |

`plan_thinking` keeps the configured form when allowed, otherwise switches form (a
substituted budget is `min(2048, max_tokens - 1)` and never grows). A live
thinking-shape 400 is learned per process and overrides the table, so a wrong entry
recovers. The settings API reports a `thinking_compatibility` warning when the
effective form differs from the configured one. `fit_thinking_budget` drops thinking
when an output override leaves no room for the budget.

The table applies to `AnthropicLLM` only. `OpenAILLM` (openai, azure, ollama) has no
thinking shape of its own: with thinking on it applies the model's `extra_params`
keys `thinking_model_name` (model override for calls without tools), `thinking_request_params` and
`thinking_extra_body`, and replays encrypted reasoning items only when the model
declares `reasoning_passthrough`. `GeminiLLM` sends no thinking parameters.

Because thinking replays signed reasoning blocks, Agent admission
(`_require_reasoning_passthrough` in `api/app/application/services/agent_service.py`)
resolves every candidate the Run might dispatch to (`ReasoningCandidates`) and rejects
the request with `CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED` unless each candidate
declares `reasoning_passthrough` and a thinking mode whose budget fits the Run's output
cap. A fallback therefore can never silently drop reasoning.

## Embeddings

`EmbeddingService` (`api/app/application/services/embedding_service.py`) resolves the
`embedding` binding (or an explicit model) on every call, checks the kind, batches by
`max_batch_size`, and validates each vector (exactly 1536 finite numbers, else
`inference.errors.embeddingInvalidVector`; count mismatch is
`embeddingCardinalityMismatch`). Results are cached in a process-local LRU of 256
entries keyed by scope, embedding-space digest, purpose and content hash.

`EmbeddingSpaceDescriptor` (`api/app/domain/models/embedding_space.py`) is the
non-secret identity of a vector space: provider, model name and id, endpoint id, a
digest of the base URL, dimensions, and a digest of semantic `extra_params` (transport
knobs, prices and secrets excluded). Knowledge-base versions and memory entries store the
descriptor digest; a query against a different space raises `EMBEDDING_SPACE_MISMATCH`
(`inference.errors.embeddingSpaceMismatch`) and requires a rebuild. No adapter can prove
an immutable provider revision, so `revision_assurance` is always `unverified_alias`.

## Token usage accounting

Two ledgers exist and must not be summed:

- **Execution usage** (authoritative): the dispatch guard records receipt-authorized
  usage phases per physical send into `execution_usage_facts`
  (`api/app/infrastructure/execution/postgres_execution_usage.py`); Run budgets, reports
  and analysis read only this. Model prices are captured into the configuration snapshot
  at send time (`PriceSnapshot`), never read back from mutable model settings.
- **Session token usage** (legacy compatibility): `LLMTokenUsageService` writes
  `llm_token_usages` rows (prompt, completion, cached, cache-write tokens) used for the
  session token summary and its estimated cost. Sends served from a replay cassette are
  not counted.

Prometheus counts provider-reported tokens in `llm_tokens_total{model,type}` with types
`input`, `output`, `cache_read` and `cache_write`.

## API reference

All routes are under `/api/inference` and require an authenticated workspace context.

| Method and path | Purpose |
| --- | --- |
| `GET /endpoints`, `GET /endpoints/{id}` | List or read endpoints visible in the scope (no credential). |
| `POST /endpoints`, `PUT /endpoints/{id}`, `DELETE /endpoints/{id}` | Mutate endpoints (global: admin only). |
| `GET /models`, `GET /models/{id}` | List or read models. |
| `POST /models`, `PUT /models/{id}`, `DELETE /models/{id}` | Mutate models. |
| `POST /models/{id}/probe` | Send `Reply with OK.` (chat) or one embedding; audited as `inference_model_probe`. |
| `GET /bindings` | Effective bindings for the scope. |
| `PUT /bindings/{purpose}` | Set a binding; body `model_id`, `binding_scope` (`workspace` / `global`). |
| `DELETE /bindings/{purpose}?binding_scope=` | Remove the scoped binding; inheritance resumes. |
| `GET /status` | Capabilities, breaker states, multimodal and resilience metrics (`Cache-Control: no-store`). |

Common error keys: `endpointNotFound`, `endpointNameRequired`, `modelNotFound`,
`bindingNotConfigured`, `bindingModelUnavailable`, `bindingKindMismatch`,
`credentialRequired`, `baseUrlRequired`, `baseUrlRejected`, `unsupportedProviderKind`,
`endpointInUse`, `modelInUse`, `emptyProbeResponse`, `embeddingDimensionMismatch`,
`embeddingRequestFailed`, `embeddingSpaceMismatch`, `probeFailed` (all prefixed
`inference.errors.`).

## Operations

- Fresh installations seed an Execution Policy with knowledge-base vectors, rerank,
  GraphRAG and OCR disabled; text ingestion and keyword retrieval need no binding.
  Configure models first, then enable the policy fields (see
  [knowledge base](knowledge-base.md) and the
  [knowledge tutorial](../tutorials/02-internal-knowledge-base.md)).
- For a demo seed, `api/app/seed_demo.py` reads `DEMO_INFERENCE_BASE_URL`,
  `DEMO_INFERENCE_CREDENTIAL`, `DEMO_INFERENCE_MODEL` and `DEMO_INFERENCE_PROVIDER`.
  Production credentials belong in the authenticated API/UI.
- Keep `API_KEY_SECRET` stable across restarts and replicas; losing it makes every stored
  credential undecryptable. To rotate, set a new secret and id, move the old pair into
  `API_KEY_PREVIOUS_SECRETS`, and re-save credentials.
- An open circuit shows up in `/api/inference/status`; it closes after
  `breaker_open_ttl_seconds` and one successful probe.
