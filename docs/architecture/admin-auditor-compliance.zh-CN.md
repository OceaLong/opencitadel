# 管理员、审计员与合规

[English](admin-auditor-compliance.md)

平台管理与审计是不同权限。Admin 管理平台资源；Auditor 读取治理与证据，但不能修改产品或
执行状态。

## Read Model

合规 UI 只消费正式、按 Owner Scope 的投影：

- Session Metadata 与冻结的 Operator Scope/Domain；
- Run Family、State、创建与终止时间；
- Approval Request、Decision、Actor、Subject 与 Feedback；
- Activity Type、State、Attempt 与脱敏 Failure Code；
- Execution Event 与 Audit Chain 校验状态；
- Patrol Finding 与 Remediation Outcome。

这些 View 不从 UI Event 或 Audit 文本重建工作流状态。Run、Approval 与 Activity 行来自正式
执行投影；Audit Chain 提供独立 Action Evidence。

## 主要 Endpoint

- `GET /api/admin/governance/overview`：审批积压/结果、每日 Approval Request 与 Activity
  Failure、Patrol Trend、Remediation Status、Audit Chain Status。
- `GET /api/admin/governance/sessions/{id}/profile`：单 Session 的 Run、Approval、Activity
  与已验证 Chain Timeline。
- `GET /api/admin/evidence/sessions`：可出证 Session 与 Event 数量。
- `GET /api/admin/evidence/sessions/{id}/package`：签名、脱敏 Evidence Archive；查询参数
  `include_content`（附脱敏原文）、`anchor`（请求时间戳锚定）。每次导出（含 404/失败）写
  审计 `evidence.package.export`，记录两个参数、结果、`content_bytes`、`content_truncated`
  与包 sha256；审计写入失败则不返回包。
- `GET /api/compliance/signing-keys`：证据签名公钥（离线校验的信任锚）。
- `GET /api/admin/audit/verify-chain`：平台 Chain Verification。
- `GET /api/admin/audit/verify-chain/sessions/{session_id}`：Session Chain Verification。
- `GET /api/admin/compliance/report`：聚合合规报告，支持 `framework`、`start`、`end`
  与 `format=json|md|pdf`。PDF Renderer 不可用时返回 HTTP 501，错误键为
  `apiErrors.compliance.pdfUnavailable`。

跨 Owner Session 访问由服务端在 Auditor Authority 下解析；普通用户不能用这些 Endpoint 枚举
外部资源。

## Evidence Package

证据包由服务端代码生成，不调用 LLM。ZIP 成员使用固定时间戳（1980-01-01），`execution/`
下的 JSON 为规范化编码（键排序、紧凑），同一数据重复导出这些文件逐字节一致；Manifest 的
`generated_at` 与审计材料（含上一次导出的审计记录）会变化，因此整包不保证字节一致。
它包含 Manifest、JSON/Markdown Governance Profile、Audit Material、授权范围内的 Artifact
Metadata/Content，以及 Renderer 可用时的 PDF Summary。Audit 与 Governance Export Data
做脱敏；授权 Artifact 原始字节不经过 Profile Redactor。Manifest 包含 Session Metadata、
Chain Verification Result 与 File Digest，其 HMAC Signature 支持离线完整性验证。

`execution/` 目录（总是存在，Session 无 Run 时为空）：`runs/{run_id}/events.json` 为正式公开
事件流的结构字段（自由文本只列字段名于 `omitted_fields`；每 Run 至多 5000 条，超出标
`truncated`）；`invocations/{invocation_id}.json` 为契约/参数/目标/结果 digest、策略评估
（tier、策略修订 digest、命中策略 id）、审批决定、preview digest 与输入/输出原文 digest；
`model_calls/{activity_id}.json` 为 usage 与 payload digest。`include_content=true` 时附
`content/{digest}.json`：捕获原文再经 `sanitize_content` 与逐字符串秘密扫描（含 JSON 字符串与
转义 JSON；单个字符串超过 512 Ki 字符时整体替换为 `[REDACTED:oversized]`），总字节受 `EVIDENCE_MAX_CONTENT_BYTES`（默认 1 MiB，上限 64 MiB）限制，超限只保留
引用并在 Manifest `execution.content_truncated`/`content_omitted` 标出。对象存储引用、provider
locator、决定载荷等内部引用不出包。Manifest 新增 `execution` 与 `anchor`，`file_hashes` 按文件名
排序。Patrol 证据包复用同一构建器，因此同样带 `execution/` 目录（不含原文）与上述 Manifest 字段。

签名与锚定（第四阶段）：`manifest.json` 以 Ed25519 签名（`signatures.json`，公钥在
`signing-keys.json`；密钥由 API 首次启动生成并以 `SECRETS_KEK` 加密入库，或经仅 API 可见的
`EVIDENCE_SIGNING_*` 预置），并保留兼容 HMAC（`chain-signature.txt`）。`anchor=true` 且
`EVIDENCE_ANCHOR=rfc3161` 或 `transparency_log` 时，`anchor/` 下附 `sha256(manifest.json)` 的回执；锚定
失败从不阻断导出：Manifest 记 `anchor_unavailable`，`evidence_anchor_unavailable_total` 加一。
`scripts/verify_evidence_package.py` 依据可信公钥离线校验证据包（退出码 0 通过、1 失败、2 用法错误、
3 未完全可信）；信任模型与参数见[部署](../operations/deployment.zh-CN.md#配置与-secret)。

可选 PDF 能力缺失不会改变 Source Evidence，Package 会记录缺项。Chain Check 失败会
记录在 Profile/Manifest，仍可生成并签名导出。有效 Package Signature 证明导出字节未被
修改，不代表 Event/Audit Chain 已通过校验。

## UI

- `/admin/governance`：平台治理趋势。
- `/admin/compliance`：Evidence Session 与导出。
- `/admin/compliance/sessions/[sessionId]`：正式 Governance Profile。
- `/admin/audit`：Audit 搜索与 Chain Verification。

Auditor View 隐藏所有 Mutation Control。Admin Mutation Route 仍需 CSRF、明确 Role Check、
Scope Validation 与追加式 Audit Recording。
