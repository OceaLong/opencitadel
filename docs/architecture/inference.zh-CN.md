# 推理（Inference）

[English](inference.md)

推理控制面是 OpenCitadel 获取「如何调用语言模型 / 向量模型」的唯一入口。所有 Chat 调用
（Ask 与 Agent Run、知识库 GraphRAG 与 OCR、重排、探测）以及所有 Embedding 调用（知识库
向量、记忆向量）都通过它解析出一个已配置的模型。系统没有环境变量密钥兜底、没有隐式默认
模型，向量也没有第二条凭证路径：选择无法解析或无权访问时，调用以稳定的
`inference.errors.*` 错误键失败关闭。

同一模块还负责 Provider 适配器、单次调用内的韧性层（重试、Redis 熔断、受控降级）、
Anthropic thinking 兼容、向量索引使用的 Embedding 空间标识，以及遗留的会话 Token 账本。

## 资源模型

![推理资源归属](../assets/diagrams/inference-ownership.png)

三类显式资源，定义在 `api/app/domain/models/inference.py`，分别存放于
`inference_endpoints`、`inference_models`、`inference_bindings`：

| 资源 | 持有内容 | 说明 |
| --- | --- | --- |
| `InferenceEndpoint` | `display_name`、`provider`、`base_url`、加密的 `credential`、`visibility`（`global` / `private`）、归属作用域 | `base_url` 必须通过出站 URL 策略（`resolve_outbound_url`、允许端口、私网主机白名单）；可见性创建后不可修改。 |
| `InferenceModel` | `endpoint_id`、`display_name`、`model_name`、`kind`（`chat` / `embedding`）、类型化 `settings`、`capabilities`、`extra_params`、每百万 Token 输入/输出单价 | `settings.kind` 必须与 `kind` 一致；Embedding 模型不能声明 Chat 能力。 |
| `InferenceBinding` | 某个作用域下 `purpose`（`chat` / `embedding` / `rerank`）对应的 `model_id` | 在 `(scope_type, scope_key, purpose)` 上唯一；`scope_type` 为 `global`、`user` 或 `team`。 |

删除有先后顺序：端点下仍有模型时返回 `inference.errors.endpointInUse`；模型被任一绑定
引用时返回 `inference.errors.modelInUse`（外键为 `RESTRICT`）。

### 类型化设置与能力

`ChatModelSettings`：`temperature`（0–2，默认 0.7）、`max_output_tokens`（默认 8192），
可选 `thinking_mode`（`adaptive` 或 `budget`）与 `thinking_budget_tokens`（仅且必须在
`budget` 模式下提供，至少 1024 且小于 `max_output_tokens`）。

`EmbeddingModelSettings`：`dimensions` 固定为平台值
`PLATFORM_EMBEDDING_DIMENSIONS = 1536`；`max_batch_size` 为 1–2048（默认 64）。

`InferenceCapabilities`（仅 Chat）：`vision`、`vision_with_tools`、`audio`、`video`、
`image_generation`，图像限制（`max_image_bytes` 5 MiB、`max_images_per_request` 8、
`max_video_frames` 8、`image_encoding` 为 `data_url` / `url`），`structured_output`
（`auto` / `json_schema` / `json_object` / `none`）以及 `reasoning_passthrough`。最后一项
声明适配器会原样回放带签名的 Provider 推理块；它只在为 true 时才序列化，保证既有摘要不变。

### 作用域与权限

`api/app/interfaces/endpoints/inference_routes.py` 中的路由约束：

- 只有平台管理员可以创建、修改、删除 `global` 端点和模型；其他调用方提交的资源会被强制
  设为 `visibility=private`，并绑定到调用者（团队工作区下同时绑定团队）。
- 全局绑定需要平台管理员；团队绑定需要团队 `OWNER` 或 `ADMIN`；个人绑定属于调用者本人。
  审计员不能写入（`require_non_auditor`）。
- 模型及其端点都必须在当前 `OwnerScope` 下可见。

### 解析顺序

`InferenceBindingRepository.get_effective_binding` 先取当前作用域的精确绑定，没有则取
全局绑定。在此基础上：

1. `InferenceModelService.resolve_chat(model_id)`：显式指定模型时直接使用（必须是
   `chat`），否则使用生效的 `chat` 绑定。
2. `InferenceBindingService.resolve(purpose)` 校验用途与类型匹配（`chat`、`rerank`
   需要 Chat 模型，`embedding` 需要 Embedding 模型）。
3. 缺少 `rerank` 绑定时回退到 `chat` 绑定。
4. 端点必须可调用：需要凭证的 Provider 在凭证为空时返回
   `inference.errors.credentialRequired`。

Agent/Ask Run 中的知识库重排并不读取 `rerank` 绑定，而是使用 Run 选定的 Chat 模型，
否则使用 Chat 绑定（见 `api/app/application/execution/agent_tool_catalog.py` 中的
`_rerank_llm`）。`rerank` 用途仍会被校验，并出现在能力 API 中。

## Provider 与适配器

`api/app/infrastructure/external/inference/registry.py` 是唯一的 Provider 表：

| Provider | 支持类型 | 凭证 | 默认 Base URL | Chat 适配器 |
| --- | --- | --- | --- | --- |
| `openai` | chat、embedding | 必填 | `https://api.openai.com/v1` | `OpenAILLM` |
| `azure` | chat、embedding | 必填 | （无） | `OpenAILLM` |
| `ollama` | chat、embedding | 可选 | `http://localhost:11434/v1` | `OpenAILLM` |
| `anthropic` | chat | 必填 | `https://api.anthropic.com` | `AnthropicLLM` |
| `gemini` | chat | 必填 | `https://generativelanguage.googleapis.com` | `GeminiLLM` |

所有支持 Embedding 的 Provider 统一使用 `OpenAICompatibleEmbedding`
（`api/app/infrastructure/external/inference/embedding.py`）。不支持的 Provider/类型组合
在持久化之前就被拒绝（`inference.errors.unsupportedProviderKind`）。

每次适配器发送都经过 `api/app/infrastructure/external/llm/dispatch.py`：要求当前持有
有效的 Activity 租约；每次物理发送恰好消耗一个 dispatch guard 许可（预算与存储准入）；
可以从回放 cassette 直接返回；记录脱敏后的响应形态（`response_capture.py` 只保留文本、
工具调用、结束原因、响应模型，推理内容只留摘要）。来自 Provider 官方主机的确定性拒绝
（例如 `api.openai.com` 返回 400/401/403/404/429）会释放物理占用；超时和服务端错误仍记为
「未知」。

## 凭证

端点凭证由 `ApiKeyCipher`（`api/app/infrastructure/security/api_key_cipher.py`）加密为
版本化信封 `v2.<key_id>.<fernet token>`，`credential_encryption` 列记录 `fernet_v2`。
Fernet 密钥由 `sha256(API_KEY_SECRET)` 派生；`API_KEY_SECRET_ID`（默认 `primary`）标识当前
密钥，`API_KEY_PREVIOUS_SECRETS` 把旧 key id 映射到旧密钥，使轮换期间的存量数据仍可解密。
生产环境不允许 key id 为空。

API 响应从不返回凭证本身，只返回 `credential_configured`。更新时凭证留空则保留原值。
同一个加密器也用于保护定时任务的 Webhook 密钥，以及 MCP/A2A 记录里看起来像密钥的内联值
（`url`、`headers`、`env`）；以 `secret://` 引用的集成密钥使用独立的 `SECRETS_KEK` 方案
（见[安全](security.zh-CN.md)）。

## 能力与状态

`GET /api/capabilities`（`CapabilityService`）按归属作用域投影可用性，状态为
`available`、`degraded`、`not_configured`、`disabled`、`denied`，并附稳定的 `reason_key`。
与推理相关的部分：

- `chat` 解析 Chat 绑定；A2A 与 Chat 状态一致。
- 除非当前 Execution Policy 打开 `memory.vector_enabled` 或
  `knowledge_base.vector_enabled`，`embedding` 为 `disabled`（`allVectorConsumersDisabled`）。
- 除非打开 `knowledge_base.rerank.enabled`，`rerank` 为 `disabled`。
- 解析出错时：冲突类错误为 `not_configured`，其他错误为 `degraded`。

`GET /api/inference/status` 额外返回每个可解析 Chat 模型的熔断状态和进程指标
（`multimodal_requests`、`multimodal_fallbacks`、`resilience_events`）。UI 在
**设置 → 推理**（`ui/src/components/settings/inference-settings.tsx`）中展示这两部分。

## 调用路径与韧性

![Chat 模型调用路径](../assets/diagrams/inference-call-path.png)

Chat 客户端由 `create_resilient_llm` 创建并包装为 `ResilientLLMClient`
（`api/app/infrastructure/external/llm/resilient_llm.py`）。它是单次 Activity 调用内唯一的
重试权威；执行内核的持久化 Activity 重试是另一层、会被记录的工作流决策，两者从不共享
计数器（见[执行内核](execution-kernel.zh-CN.md)）。

配置来自 Run 冻结的 Execution Policy 中的 `model_resilience` 段
（`api/app/domain/runtime_policy/execution.py` 中的 `ModelResiliencePolicy`）：

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `enabled` | `true` | 熔断开关（关闭时全部放行、不记录）。 |
| `max_attempts_per_call` | 3（1–10） | 每个候选的尝试次数。 |
| `max_call_budget_seconds` | 120（≤600） | 墙钟预算，超出后不再发起新尝试。 |
| `fallback_enabled` | `false` | 可重试错误时切换到下一个候选。 |
| `allow_cross_provider_fallback` | `false` | 普通降级是否允许跨 Provider。 |
| `fallback_on_quota_exceeded` | `true` | 配额耗尽时切换到下一个候选。 |
| `allow_cross_provider_fallback_on_quota` | `true` | 配额降级是否允许跨 Provider。 |
| `breaker_window_seconds` | 60 | 错误滑动窗口。 |
| `breaker_error_threshold` | 5 | 窗口内达到该错误数即开路。 |
| `breaker_open_ttl_seconds` | 60 | 开路持续时间。 |
| `breaker_halfopen_probe_timeout_seconds` | 10 | 开路结束后探测名额的 TTL。 |
| `fast_fail_on_open_circuit` | `true` | 跳过熔断开路的候选。 |

**候选链。** `ordered_candidates`（`api/app/domain/models/inference_candidates.py`）依次
返回主模型、同 Provider 候选，以及（任一已启用降级模式允许跨 Provider 时）跨 Provider
候选。候选来自同一作用域的 `list_resolved_chat_models`，且凭证必须可用；请求带图片时
只接受 `capabilities.vision` 为真的候选。预备上下文派发可以用冻结的候选证明替代这一步
（`current_candidate_authority`）。

**尝试。** 每个候选的错误由 `api/app/domain/utils/llm_retry.py` 分类：命中配额标记
（`insufficient_quota`、`exceeded your current quota` 等）时，若开启配额降级则把该候选
标记为耗尽并切换；可重试错误（429、5xx、超时、连接重置、overloaded）按
`min(2^(n-1), 8)` 秒退避后重试；其余错误立即失败。一个候选用尽后，只有「配额类错误且开启
配额降级」或「可重试错误且任一降级模式开启」才会前进到下一个候选。
`AnthropicMessageOrderError`（请求形态错误）直接抛出，不重试也不降级。

**流式。** 首个分片之前，流式调用遵循同样规则；带图片的请求遇到可重试的多模态错误时，
会把图片降级为文本再重试一次。首个分片之后候选固定：传输中断或 5xx/429 可以在预算内对
同一候选重试（消费方会收到 `{"stream_reset": true}` 分片并丢弃已收到的部分输出）；否则
抛出 `StreamInterrupted(after_first_chunk=True)`。

**熔断器。** `LLMCircuitBreaker`（`api/app/infrastructure/external/llm/circuit_breaker.py`）
在 Redis 中按模型保存状态（有序集合 `cb:errors:<model_id>`、`cb:open_until:<model_id>`、
`cb:probe:<model_id>`），由 Lua 脚本原子更新。只有基础设施类错误计数（可重试，且不是
400/422/参数校验/上下文超长/内容过滤）。开路 TTL 结束后，只有一个调用方能通过 `SET NX`
拿到探测名额（半开）；成功则清除全部键。Redis 出错时放行（fail open）。熔断器不会结束或
取消 Run。

**失败码。** 候选链耗尽时抛出 `ModelUnavailableError`，错误码来自
`api/app/domain/models/error_codes.py`：`MODEL_NOT_CONFIGURED`、`MODEL_RATE_LIMITED`、
`MODEL_TIMEOUT`、`MODEL_QUOTA_EXCEEDED`、`MODEL_INVALID_REQUEST`、`MODEL_UNAVAILABLE`、
`INFRASTRUCTURE_FAILED`。Provider 的原始错误体不会进入公开事件。

## Thinking 与推理

Thinking 在 Chat 模型上配置（`thinking_mode`、`thinking_budget_tokens`），按会话开启。
`api/app/domain/models/thinking_compat.py` 决定 Anthropic 调用实际发送什么：

| 模型系列（按名称判断） | 接受的形态 |
| --- | --- |
| Fable、Mythos、Opus ≥ 4.7、Sonnet ≥ 5、Haiku ≥ 5.5（凡版本 ≥ 4.7） | 仅 adaptive |
| Opus 4.6、Sonnet 4.6 | adaptive 或 budget |
| Claude 4.0–4.5 与 3.7 | 仅 budget |
| 其他 Claude 3.x | 不支持 |
| 无法解析的名称、代理、别名 | unknown（按配置发送） |

`plan_thinking` 在允许时保留配置的形态，否则切换形态（替代预算为
`min(2048, max_tokens - 1)`，且不会放大）。线上遇到 thinking 形态 400 时会在进程内记住
并覆盖上表，使表中错误能够自愈。设置 API 在实际形态与配置不一致时返回
`thinking_compatibility` 警告。输出上限被覆盖导致预算放不下时，`fit_thinking_budget`
会去掉 thinking。

上表只用于 `AnthropicLLM`。`OpenAILLM`（openai、azure、ollama）没有自己的 thinking 形态：
开启 thinking 时套用模型 `extra_params` 中的 `thinking_model_name`（无工具调用时替换模型名）、
`thinking_request_params` 和 `thinking_extra_body`，且仅在模型声明 `reasoning_passthrough`
时回放加密推理项。`GeminiLLM` 不发送 thinking 参数。

由于 thinking 需要回放带签名的推理块，Agent 准入
（`api/app/application/services/agent_service.py` 中的 `_require_reasoning_passthrough`）
会解析 Run 可能派发到的每个候选（`ReasoningCandidates`），只要有任一候选未声明
`reasoning_passthrough`，或没有 thinking 模式，或预算超出 Run 的输出上限，就以
`CONTEXT_REASONING_PASSTHROUGH_UNSUPPORTED` 拒绝。因此降级永远不会悄悄丢掉推理内容。

## Embedding

`EmbeddingService`（`api/app/application/services/embedding_service.py`）每次调用都重新
解析 `embedding` 绑定（或显式模型），校验类型，按 `max_batch_size` 分批，并校验每个向量
（必须恰好 1536 个有限数值，否则 `inference.errors.embeddingInvalidVector`；数量不符为
`embeddingCardinalityMismatch`）。结果缓存在进程内 256 条的 LRU 中，键为作用域、Embedding
空间摘要、用途与内容哈希。

`EmbeddingSpaceDescriptor`（`api/app/domain/models/embedding_space.py`）是向量空间的非敏感
标识：Provider、模型名与 id、端点 id、Base URL 摘要、维度，以及语义相关 `extra_params` 的
摘要（排除传输参数、价格与密钥）。知识库版本和记忆条目都保存该摘要；用不同空间查询会抛出
`EMBEDDING_SPACE_MISMATCH`（`inference.errors.embeddingSpaceMismatch`），需要重建索引。
目前没有适配器能证明 Provider 权重不可变，因此 `revision_assurance` 恒为
`unverified_alias`。

## Token 用量记账

存在两本账，不能相加：

- **执行用量**（权威）：dispatch guard 对每次物理发送按回执授权记录用量阶段，写入
  `execution_usage_facts`（`api/app/infrastructure/execution/postgres_execution_usage.py`）；
  Run 预算、报表和分析只读这本账。模型价格在发送时写入配置快照（`PriceSnapshot`），之后
  不再回读可变的模型设置。
- **会话 Token 用量**（遗留兼容）：`LLMTokenUsageService` 写入 `llm_token_usages`（prompt、
  completion、cached、cache-write Token），用于会话 Token 汇总及估算费用。由回放 cassette
  返回的发送不计入。

Prometheus 用 `llm_tokens_total{model,type}` 统计 Provider 上报的 Token，`type` 取值为
`input`、`output`、`cache_read`、`cache_write`。

## API 参考

所有路由位于 `/api/inference`，需要已认证的工作区上下文。

| 方法与路径 | 用途 |
| --- | --- |
| `GET /endpoints`、`GET /endpoints/{id}` | 列出或读取当前作用域可见的端点（不含凭证）。 |
| `POST /endpoints`、`PUT /endpoints/{id}`、`DELETE /endpoints/{id}` | 修改端点（全局端点仅管理员）。 |
| `GET /models`、`GET /models/{id}` | 列出或读取模型。 |
| `POST /models`、`PUT /models/{id}`、`DELETE /models/{id}` | 修改模型。 |
| `POST /models/{id}/probe` | 发送 `Reply with OK.`（Chat）或一次 Embedding；以 `inference_model_probe` 审计。 |
| `GET /bindings` | 当前作用域的生效绑定。 |
| `PUT /bindings/{purpose}` | 设置绑定；请求体含 `model_id`、`binding_scope`（`workspace` / `global`）。 |
| `DELETE /bindings/{purpose}?binding_scope=` | 删除该作用域的绑定，恢复继承。 |
| `GET /status` | 能力、熔断状态、多模态与韧性指标（`Cache-Control: no-store`）。 |

常见错误键（均带 `inference.errors.` 前缀）：`endpointNotFound`、`endpointNameRequired`、
`modelNotFound`、`bindingNotConfigured`、`bindingModelUnavailable`、`bindingKindMismatch`、
`credentialRequired`、`baseUrlRequired`、`baseUrlRejected`、`unsupportedProviderKind`、
`endpointInUse`、`modelInUse`、`emptyProbeResponse`、`embeddingDimensionMismatch`、
`embeddingRequestFailed`、`embeddingSpaceMismatch`、`probeFailed`。

## 运维要点

- 全新安装的 Execution Policy 默认关闭知识库向量、重排、GraphRAG 与 OCR；文本摄取和关键词
  检索不需要任何绑定。先配置模型，再打开对应策略字段（见[知识库](knowledge-base.zh-CN.md)
  与[知识库教程](../tutorials/02-internal-knowledge-base.zh-CN.md)）。
- 演示数据种子 `api/app/seed_demo.py` 读取 `DEMO_INFERENCE_BASE_URL`、
  `DEMO_INFERENCE_CREDENTIAL`、`DEMO_INFERENCE_MODEL`、`DEMO_INFERENCE_PROVIDER`。生产凭证
  应通过已认证的 API/UI 录入。
- `API_KEY_SECRET` 必须在重启和多副本间保持一致；丢失后所有已存凭证都无法解密。轮换时设置
  新密钥与新 id，把旧的一对放入 `API_KEY_PREVIOUS_SECRETS`，再重新保存凭证。
- 熔断开路会显示在 `/api/inference/status` 中；经过 `breaker_open_ttl_seconds` 且一次探测
  成功后自动闭合。
