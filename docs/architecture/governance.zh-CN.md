# 治理

[English](governance.md)

治理决定模型提出的工具调用能不能执行、需要谁审批、真正发出前还要再查什么。模型只能
“提议”调用，不能自己暴露、审批或执行任何能力。整套机制嵌在执行内核的 Run/Activity
协议里，每个决定都是持久化、带哈希链的事件，而不是内存里的一次判断。

本文同时覆盖治理所读取的 Runtime Policy 控制面（带类型、可版本化的配置），以及
“哪类配置归哪个来源管”的规则。

![策略决策漏斗](../assets/diagrams/governance-policy-funnel.png)

## 副作用契约

每个注册工具都带一个 `ToolExecutionPolicy`（`api/app/domain/models/tool_policy.py`）：

| 字段 | 取值 | 含义 |
| --- | --- | --- |
| `capability` | `knowledge_read`、`code_read`、`integration_read`、`web_read`、`generation`、`execution`、`unknown` | 工具提供哪类访问 |
| `effect` | `read_only`、`workspace_write`、`external_write`、`interactive`、`irreversible`、`kernel_state` | 会改变什么；`kernel_state`（plan 类工具）只改本 Run 的内核状态 |
| `idempotency` | `safe`、`idempotent_with_key`、`non_idempotent`、`unknown` | 重试是否安全 |
| `approval` | `never`、`policy`、`always` | 声明的审批模式 |
| `approval_kind` | `tool_effect`（默认）、`clarification` | UI 渲染哪种卡片 |
| `exposure_tier` | `core`、`deferred` | `deferred` 工具只有被 `tool_search` 命中后才出现 |
| `preview_capability` | `none`、`dry_run`、`diff`、`plan` | `tool.preview` 预演产出什么 |

没有声明策略的工具一律用 `CONSERVATIVE_TOOL_POLICY`：capability `unknown`、effect
`interactive`、idempotency `unknown`、approval `always`。基线规则只认
`ToolExecutionPolicy.requires_approval()` 这一处：只有 `approval=never` 且 effect 为
`read_only` 或 `kernel_state` 的调用免审批。

每轮调用时，工具策略被冻结成带版本的 `RecordedContract`
（`api/app/domain/execution/tool_contract.py`，schema 版本 1–3）。其中
`EffectContract.capability`（`api/app/domain/execution/effect.py`）描述外部副作用结果
不确定时怎么恢复：

| 副作用能力 | 恢复方式 |
| --- | --- |
| `native_safe` | 可以作为 Activity 重试再跑一次 |
| `dedupe_resolve` | 提供方幂等键 + 解析器（必须给 `key_scope`、`retention_seconds`） |
| `dedupe_only` | 只有幂等键 |
| `resolve_only` | 只有解析器 |
| `manual_only` | 绝不盲目重试；结果未知时必须人工裁定 |

结果未知由副作用日志处理，接口在 `/api/execution-runs/{run_id}/effects`
（`queries`、`resolutions`、`abandon`），详见[执行内核](execution-kernel.zh-CN.md)。

每次调用绑定一个 `ToolApprovalSubject`：invocation id 由调用 id、工具名、契约摘要、
参数摘要、作用域摘要和授权 epoch 共同派生（`api/app/application/execution/invocation_contracts.py`
的 `finalize_subject`）。两次有意为之、参数相同的调用仍是两个 invocation。

## 策略引擎与风险等级

策略用 Cedar（`cedarpy`）求值，代码在 `api/app/domain/services/policy/`。Cedar 只回答
Allow/Deny，所以每个请求分四个阶段求值，再折叠成一个 `RiskTier`（`model.decide`）：

| 阶段结果 | 等级 | 结论 |
| --- | --- | --- |
| `invoke` 被拒 | `T3` | `deny`（`POLICY_DENIED`），不发审批 |
| `auto` 允许 | `T0` | `allow`，免审批 |
| `single_approval` 允许 | `T1` | 一人审批 |
| 其余 | `T2` | 多名不同审批人达到法定人数 |

第四阶段 `self_approval` 单独决定 `self_approval_permitted`。引擎异常、结果数量不对、
任一阶段的 Cedar 求值错误都按 `T3`/`POLICY_UNAVAILABLE` 处理（失败即拒绝）。

请求编码（`schema.py`）：principal 是 `RunPrincipal::"agent:{run_id}"`（请求人、团队、
作用域类型、用途、深度）；所有工具都以 `Tool::Action::"__any__"` 求值，工具元数据在
`context.tool.*`（`name`、`family`、`effect`、`capability`、`idempotency`、`approval`、
`approval_kind`、`exposure_tier`、`integration_kind`）；修复动作是
`Remediation::Action::"restart"|"scale"|"rollback"`。context 里还有 `stage`、
`is_child_run` 和 `batch_size`（运行时请求恒为 1）。工具标了 `x-policy-visible` 的参数
只能通过封闭记录 `context.args_view` 进入 Cedar（`amount: Long`、`currency`、
`recipient_domain`、`namespace`、`target_host`、`path_prefix`），类型不对直接丢弃，不做
转换。本轮有安全发现时，`context.suspicion_score` 以 Cedar `decimal` 出现。完整参数仍进入
请求的 `input_digest`。

Cedar 之后，每个入口（运行时和模拟）都再套两层下限：

- `quorum_floor`：个人工作区里的 `T2` 变成 `T3`/`QUORUM_UNSATISFIABLE`（唯一可能的
  审批人就是请求人自己）。
- `safety_floor`：`safety.injection_detector=external` 且分数 ≥ `0.75` 时，把允许或待审批
  的等级最多提升一级（`tier_bumped_by_safety`）。它从不拒绝、不会把 `T2` 升到 `T3`，在
  个人工作区或 `governance.tiers=baseline` 下也不会产生 `T2`。

### 内置策略集

`api/app/domain/services/policy/baseline.py` 内置三段文本。Run 冻结的
`governance.tiers` 选择其一；已发布的工作区 Cedar 文本是“追加”而非替换，可以加
permit/forbid，但删不掉内置 `forbid`：

| 文本 | 工具调用 | 修复动作 |
| --- | --- | --- |
| `BASELINE_POLICY_TEXT` / `REMEDIATION_BASELINE_POLICY_TEXT`（`tiers=baseline`，默认） | 等价 `requires_approval()`：免审批 → T0，其余 T1；不产生 T2/T3。个人工作区或 `clarification` 可自审 | 全部 T1；仅个人工作区可自审 |
| `TEMPLATE_POLICY_TEXT`（`tiers=template`） | `read_only` + `native_safe` → T0；`workspace_write`/`interactive` 以及带 `dedupe_*` 的 `external_write` → T1；`external_write` + `manual_only` 和所有 `irreversible` → T2；只有 `clarification` 可自审 | T1，`rollback`（`irreversible`）为 T2 |

内置文本本身不产生 `T3`：`T3` 只来自 kill switch、工作区 `forbid`、
`QUORUM_UNSATISFIABLE` 或策略不可用。

### 冻结、复核与漂移

`api/app/application/execution/policy_evaluation.py` 对每次调用用完全相同的输入求值两次
（不含挂钟时间、预算、批大小；审批人反馈参数也排除在外）：

1. **冻结**：在 `model.call` 的 `freeze_calls` 里求值，结果记为 `PolicyEvaluated`，含
   等级、组合后的策略修订摘要、输入摘要和命中的 `@id`。之后发布的新策略只影响新 Run。
2. **发送前预检**：在 `tool.call` 里对同一冻结修订重新求值。等级或摘要不同即以
   `POLICY_DRIFT` 失败，什么都不发。

冻结的修订读不到、校验不过或编译不过，结果是 `POLICY_UNAVAILABLE`，绝不退回基线。

**Kill switch。** Operations Policy 的 `kill_switch`（`tool_names`、`integration_ids`、
`run_ids`）在每次求值前以 `require_fresh=True` 实时读取，发送预检时再读一次，所以已经
批准的调用也能被拦下（`KILL_SWITCH`，不发送）。它只能拒绝。`run_ids` 命中该 Run 及其
所有委派来源 Run。修复动作只按 `run_ids` 匹配；要停掉所有修复用
`patrol.remediation=disabled`。Operations 读取失败或过期即 `POLICY_UNAVAILABLE`。

**委派快捷通道。** Operations 的 `delegation.auto_approve_read_only`（默认关）打开后，
`agent_delegate` 调用如果显式 `tool_allowlist` 里只有只读工具，就不需要审批人。只降低普通
T1；拒绝、T2 和被安全层提升的等级不受影响。

### 工作区 Cedar 与模拟

管理员在 `/api/admin/runtime-policy/cedar` 下管理工作区文本：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/admin/runtime-policy/cedar` | 当前文本与生效集合（管理员和审计员；其他人返回 403 并写审计 `runtime_policy.cedar.read_denied`） |
| POST | `/validate` | 只校验不发布（管理员） |
| POST | `/simulate` | 对单个主体做预演，返回决定和命中 id（管理员） |
| POST | `/revisions` | 发布（管理员，带 `expected_head_version`） |

`validate_cedar_text`（`api/app/domain/runtime_policy/cedar.py`）要求：不超过 256 KiB、
只能是静态策略、每条策略有唯一且非空的 `@id`、不与内置 `@id` 冲突、通过 schema 校验，
并且追加到每段内置文本（`baseline`/`template` × `tool`/`remediation`）后都能编译。发布时
文本写入 `runtime_policy_cedar_revisions`，同一事务内新建引用该摘要的 Execution 修订。
`PolicySimulationService` 与运行时走同一个组合函数，不发请求、不写事件、不写审计。

## 预览

具备预览能力的工具，在 `T1`/`T2` 调用发起审批前先跑一个 `tool.preview` Activity，产出
`PreviewProduced`，其摘要绑定进审批主体（subject schema v2）。
`api/app/application/execution/decisions/tool_intent.py` 的 `PreviewGate` 逐个调用判断：

- 不支持预览或预览失败：T1 无预览照常审批（卡片 `preview_unavailable`）；T2 同理，除非
  冻结的 `governance.require_preview` 打开，此时 `PREVIEW_REQUIRED`（不审批、不发送）。
  clarification 调用从不预览。
- 只有 manifest 里带 `tool.preview` handler 的 Run 定义才会预览。
- 发送时重新计算预览。摘要不同就不发送，以 `TOOL_PREVIEW_CHANGED` 结束这次发送；
  `ApprovalSuperseded` 让旧审批作废，调用重新预览并生成一张新审批（收件箱
  `preview_changed=true`）。连续变化达到 `PREVIEW_CHANGE_LIMIT`（3）次则以 `TOOL_PREVIEW_UNSTABLE` 失败。

## 审批

![受治理的工具调用](../assets/diagrams/governance-approval-sequence.png)

审批是 Run 事件流里的正式事实（`ApprovalRequested`、`ApprovalDecided`、
`ApprovalQuorumProgress`、`ApprovalEscalated`、`ApprovalExtended`、`ApprovalExpired`、
`ApprovalSuperseded`、`ApprovalBatchRequested`、`ApprovalBatchExpired`，以及定时器到点但审批
暂时不能裁决时的 `ApprovalTimerDeferred`），投影到
`execution_approval_projection`。提示词、聊天消息、模型输出都不能审批任何东西，只有决策
接口可以。

### 接口（`api/app/interfaces/endpoints/approval_routes.py`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/approvals` | 当前工作区的审批收件箱；`status`（`pending`、`approved`、`rejected`、`declined_with_feedback`、`cancelled`、`expired`），`limit` 1–200（默认 50），`offset`，`group_by=root_run` |
| POST | `/api/approval-batches/{approval_id}/commands/decide` | 单条审批；`decision` = `approved` / `rejected` / `declined_with_feedback`，`feedback` ≤ 2048 字符；审计员不可用 |
| POST | `/api/approval-batches/{batch_id}/commands/decide-batch` | 同一轮 1–16 个不重复的 invocation，每项带 `expected_subject_digest`；审计员不可用 |
| POST | `/api/service/approval-batches/{approval_id}/commands/decide` | 显式声明 `approvals:decide` 的服务 Key |

收件箱条目带冻结的 `tier`、`matched_policy_ids`、`quorum_progress`（T2 待审时为
`approvals`/`required`）、`preview_status`（`ready`/`preview_unavailable`/`none`）、
`preview_changed`、`preview_summary`、`credential_scopes`（只有集成名和范围，绝无凭据
值），委派子 Run 还带 `lineage` 和父 Run 的 `brief`。

**批量。** 同一轮里需要审批的调用共享一个批次，但按 invocation 分别裁决。`decide-batch`
逐项返回状态：`applied`、`subject_changed`（审批人看到的摘要已过期）或 `not_pending`。
批次待审期间，本轮无需审批的调用继续执行。`declined_with_feedback` 把审批人的文字作为
`TOOL_DECLINED` 结果交还模型，Run 继续。

### 谁能审批（`approver_eligibility.py`）

始终成立：审计员不能审批（`AUDITOR_CANNOT_DECIDE`）；同一审批人第二次投票被拒
（`QUORUM_DUPLICATE_APPROVER`）；团队里审批人必须仍是成员（在团队审批锁下读取）；
`clarification` 只能由请求人回答；T2 永远不能自审；`governance.self_approval=deny` 禁止
其他一切自审（`SELF_APPROVAL_FORBIDDEN`）。拒绝返回 403，错误码在 `data.code`，不落任何
写入。

| 冻结的 `governance.tiers` | 可审批的人 | 请求人自审 |
| --- | --- | --- |
| `baseline` | 任一团队成员 | T1 可以 |
| `template` | 团队 `owner`/`admin`，或团队某个审批组的成员 | 仅当冻结决定里 `self_approval_permitted` 为真 |

每张法定人数票都会重新检查资格：已离队、被停用或变成审计员的用户的票会被剔除。
`governance.quorum`（默认 2，范围 2–5）决定 T2 需要几位不同审批人。

审批组是团队级资源（`approver_groups`、`approver_group_members`），由团队 owner/admin 在
`/api/teams/{team_id}/approver-groups` 下管理（`GET`、`POST`、`PATCH /{group_id}`、
`DELETE /{group_id}`、`PUT|DELETE /{group_id}/members/{user_id}`）。

**服务 Key 作为审批人。** 显式声明了 `approvals:decide` 的 Key 以 `service_key:<id>`
身份、按其所有者的资格审批。只能审批只需一人、且不是 clarification 的 T0/T1。拒绝时
返回 `APPROVER_NOT_ELIGIBLE`，`data.reason` 为：`SERVICE_KEY_TIER_NOT_ALLOWED`、
`SERVICE_KEY_QUORUM_NOT_ALLOWED`、`SERVICE_KEY_KIND_NOT_ALLOWED`、
`SERVICE_KEY_SCOPE_MISMATCH`（Key 没绑定到该审批的团队，也不是个人空间所有者的未绑定
Key）、`SERVICE_KEY_OWNER_NOT_ELIGIBLE`、`SERVICE_KEY_REVOKED`、
`SERVICE_KEY_SCOPE_MISSING`（`legacy_full` Key 没有审批权）。请求人自己建的 Key 视同
请求人。

### 过期与升级

发起审批时会排一个持久定时器。窗口由 Operations Policy 的 `approval.ttl_minutes` 决定
（默认 1440，最大 43 200）。到期按冻结的 `governance.on_expire` 处理：`cancel_run`
（默认）、`decline_with_feedback`（模型收到 `TOOL_DECLINED`，Run 继续）或
`extend_once`（`ApprovalExtended`，再到期则拒绝）。在此之前，待审审批按
`governance.escalation.chain`（`approver_group` → `team_owner` → `webhook`）升级，第一跳在
TTL 的 `at_fraction`（默认 0.75）处。webhook URL 在发送时再次过出站 SSRF 校验，经 outbox
目标 `approval.escalation` 投递。

### 审批审计

每个决定都在同一事务内往 `execution_approval_audit_outbox` 写一行审批审计；审计写入失败
则整个决定回滚。内核带退避把这些行投递到审计链，失败 `MAX_DELIVERY_ATTEMPTS`（10）次后
停放（gauge `execution_approval_audit_parked_rows`，
`api/app/infrastructure/execution/postgres_approval_audit.py`）。

## Run 主体与委派授权

每个 Run 以 `agent:{run_id}` 身份运行，持有在准入事务里签发的 `DelegatedGrant`
（`api/app/application/execution/run_grants.py`，表 `execution_run_principals`、
`execution_delegated_grants`）：

- 工具与集成来自请求人的 Skill（allow-list 和 MCP/A2A server 引用）；Skill 不可见或被禁用
  则什么都不授；没有 Skill 时授予 `*`（即请求人本身的权限，每次发送都复核）。内核工具
  （plan、上下文分页、`tool_search`、`skill_load`）永远不会被收窄掉。
- 知识库版本是 Run 绑定的那些；预算来自冻结的策略。
- 默认有效期 `DEFAULT_GRANT_TTL` = 30 天。
- 委派子 Run 继承请求人和团队，深度为父 Run + 1，授权收窄到父 Run 的子集；父授权被撤销、
  过期或缺失则子 Run 被拒。

发送时 `PostgresRunGrantGuard`（`api/app/infrastructure/security/run_grant_authorization.py`）
对授权行加 `FOR SHARE`，对请求人的 `users`/`team_members` 行加 `FOR KEY SHARE`，一直持有到
物理发送返回。因此撤销授权（`POST /api/execution-runs/{run_id}/grant/revoke`，取消 Run 时
也会撤销）、移出团队、删除团队或删除用户，要么先提交（调用以 `TOOL_AUTHORIZATION_CHANGED`
失败，不发送），要么等这次发送结束。发送途中提交的用户状态变更只拦下一次发送。数据库侧的校验见[安全](security.zh-CN.md#run-grant-信封)。

`code_execute` 发起的程序化调用在父 invocation 冻结的作用域和授权下逐个复核；只有冻结
契约为 `read_only` + `native_safe` 的工具能被代码调用（`TOOL_NOT_CALLABLE_FROM_CODE`），
单次最多 `agent.code_tool_callbacks_max`（默认 50）次
（`api/app/application/execution/code_callbacks.py`）。

## Runtime Policy 控制面

Runtime Policy 是线上领域行为的唯一权威。PostgreSQL 保存不可变的带类型修订和一个原子
head；Redis 只传刷新提示。

| 族 | 模型 | 语义 |
| --- | --- | --- |
| Execution Policy | `api/app/domain/runtime_policy/execution.py` | 准入时冻结进每个 Run（`RunPolicySnapshot`）；重试、审批、重启、回放看到的值一致 |
| Operations Policy | `api/app/domain/runtime_policy/operations.py` | 实时；每个边界点重新读取（流量、调度、巡检、沙箱、源访问、GC、保留、kill switch、出站） |

### 与治理相关的字段

| 字段 | 族 | 默认 | 作用 |
| --- | --- | --- | --- |
| `governance.tiers` | Execution | `baseline` | 选择内置策略文本 |
| `governance.cedar_revision_digest` | Execution | 无 | 追加的工作区 Cedar 修订 |
| `governance.self_approval` | Execution | `policy` | `deny` 禁止自审 |
| `governance.quorum` | Execution | 2（2–5） | T2 审批人数 |
| `governance.on_expire` | Execution | `cancel_run` | 或 `decline_with_feedback`、`extend_once` |
| `governance.escalation.{at_fraction,chain,webhook_url}` | Execution | 0.75、`approver_group → team_owner → webhook`、无 | 升级 |
| `governance.require_preview` | Execution | false | T2 无可用预览 → `PREVIEW_REQUIRED` |
| `safety.secret_scan` | Execution | true | 工具结果进模型前脱敏密钥 |
| `safety.injection_detector` | Execution | `heuristic` | `off` / `heuristic` / `external`（需要 `safety.external_endpoint`） |
| `agent.delegation.{max_depth,max_fanout,default_budget_fraction}` | Execution | 1、4、0.25 | 委派上限 |
| `approval.ttl_minutes` | Operations | 1440 | 审批窗口 |
| `delegation.auto_approve_read_only` | Operations | false | 见上文 |
| `kill_switch.{tool_names,integration_ids,run_ids}` | Operations | 空 | 只拒不放 |
| `egress_proxy.mode` | Operations | `denylist` | 见[安全](security.zh-CN.md#出站) |
| `patrol.remediation` | Operations | `disabled` | 修复总开关 |

`governance`、`safety`（以及后加的 agent 字段）只有在偏离默认值时才进入规范化字节，所以
旧修订和 Run 快照的摘要保持不变。

### 修订、head 与 CAS

表：`execution_policy_revisions`、`operations_policy_revisions`、
`runtime_policy_cedar_revisions`、`runtime_policy_heads`。修订不可变（触发器
`opencitadel_reject_runtime_policy_revision_mutation`）。head 指向一个 Execution 修订和
一个 Operations 修订，并带单调递增的版本号。

| 方法 | 路径 |
| --- | --- |
| GET | `/api/runtime-policies/execution`、`/api/runtime-policies/operations` |
| GET / POST | `/api/runtime-policies/{execution|operations}/revisions` |
| POST | `/api/runtime-policies/{execution|operations}/revisions/{revision_id}/restore` |

全部仅限管理员。新建修订即原子激活；每次写入都带 `expected_head_version`，不匹配返回 409
`runtimePolicy.headConflict` 并附当前 head（UI 保留草稿）。恢复是把历史修订复制成一个新
修订。

读取方（`api/app/application/services/runtime_policy_reader.py`）对照 head 校验两个修订
的族、schema 版本和规范化摘要。刷新间隔 `POLICY_HEAD_REFRESH_INTERVAL_SECONDS`（默认
5 秒），最大陈旧度 `POLICY_MAX_STALENESS_SECONDS`（默认 30 秒）。错误一律失败即拒绝，返回
503：`runtimePolicy.integrity`、`runtimePolicy.unavailable`（带 `transient`）、
`runtimePolicy.stale`。读到过一次已校验的数据后，存储的瞬时故障可以在陈旧窗口内继续用
缓存，但 readiness 会报不可用。

空库由迁移（`api/app/migrate_runtime_policy_seed.py`）写入初始策略：向量检索、重排、
GraphRAG、OCR 都关闭；bootstrap 不会覆盖已有 head。`SANDBOX_RUNTIME_CLASS_NAME`、
`SANDBOX_RUNTIME_CLASS_USER_NAMESPACES`、`SANDBOX_CHROMIUM_SANDBOX` 只用于初始化第一个
Operations head。

## 配置来源

每个值只有一个权威来源，不在来源之间复制，策略字段也没有环境变量兜底。

| 类别 | 权威 | 例子 |
| --- | --- | --- |
| 进程拓扑、密钥、安全上限 | Deployment Settings（`api/core/config.py`、`.env`、Kubernetes Secret） | 数据库凭据、`JWT_SECRET`、`SECRETS_KEK`、沙箱驱动/镜像、执行容量、队列保留 |
| 线上领域行为 | Runtime Policy head（PostgreSQL） | agent 上限、治理、kill switch、沙箱限额、保留期 |
| 集成 | 按所有者作用域的数据行 | 推理端点/模型/绑定、MCP 与 A2A server、Skill |
| 产品数据 | 领域表 | 会话、任务、巡检包、知识库版本 |

变更规则：新增策略字段要同时改类型模型、种子、管理表单、OpenAPI 契约和测试；新增部署
配置要改 `api/core/config.py`、`deploy/config/.env.reference` 以及 Compose/Helm 适配（只有
属于基础启动选项时才加进 `.env.example`）。密钥绝不进入 Runtime Policy 修订、公开投影或
UI 事件。见[部署](../operations/deployment.zh-CN.md)。

## 证据与指标

正式的 Run、审批、Activity 投影支撑单会话治理档案和管理员总览
（`GovernanceProfileService`、`GovernanceOverviewService`）。证据包记录每个 invocation
的契约、等级、策略修订摘要、命中 id、审批决定和预览摘要；打包与签名见
[安全](security.zh-CN.md#审计链证据与合规)。待审或被拒的审批绝不会显示成工具执行成功。

计数器（标签只用有限的类别，从不放标识符；大多在内核里记录）：
`policy_decisions_total{tier,outcome}`、`policy_drift_total`、
`approval_escalations_total{level}`、`credential_leak_blocked_total{surface,kind}`、
`secret_redactions_total{source_kind,kind}`、`credential_redactions_total{surface,kind}`、
`injection_classifier_fallbacks_total{reason}`、`evidence_anchor_unavailable_total{kind}`，
以及 `governance_*` 系列（`governance_policy_denials_total`、
`governance_tool_executions_total`、`governance_approval_decision_seconds`、
`governance_remediation_transitions_total`、`governance_audit_chain_verifications_total`；
`api/app/infrastructure/observability/governance_metrics.py`）。
见[可观测性](../operations/observability.zh-CN.md)。

## 运维要点

- 409 head 冲突说明有人同时在改：重新加载、重做修改、再发布，不要盲目重试。
- 修订表和 `runtime_policy_heads` 一起备份。
- 把 `governance.tiers` 切到 `template` 只影响新 Run；切换前确认每个团队都有
  owner/admin 或审批组，否则 T1 调用会一直等到过期。
- 紧急情况用 kill switch；它在 5 秒刷新间隔内生效，读到超过 30 秒的数据即拒绝。
- 发布工作区 Cedar 前，先对典型工具跑一遍模拟。

相关：[执行内核](execution-kernel.zh-CN.md)、[Agent 能力](agent-capabilities.zh-CN.md)、
[安全](security.zh-CN.md)、[Ops Patrol](ops-patrol.zh-CN.md)、
[10 分钟治理演示](../tutorials/07-ten-minute-governance-demo.zh-CN.md)。
