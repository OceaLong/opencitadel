import { get, post } from "./fetch";
import type { components } from "./generated/schema";

export type ExecutionPolicy = components["schemas"]["ExecutionPolicy"];
export type ExecutionPolicyInput = components["schemas"]["ExecutionPolicy"];
export type OperationsPolicy = components["schemas"]["OperationsPolicy"];
export type OperationsPolicyInput = components["schemas"]["OperationsPolicy"];
export type ActiveExecutionPolicy = components["schemas"]["ActiveExecutionPolicyResponse"];
export type ActiveOperationsPolicy = components["schemas"]["ActiveOperationsPolicyResponse"];
export type RuntimePolicyHead = components["schemas"]["RuntimePolicyHeadResponse"];
export type ExecutionPolicyRevision = components["schemas"]["ExecutionPolicyRevisionResponse"];
export type OperationsPolicyRevision = components["schemas"]["OperationsPolicyRevisionResponse"];
export type ExecutionPolicyRevisionPage =
  components["schemas"]["ExecutionPolicyRevisionListResponse"];
export type OperationsPolicyRevisionPage =
  components["schemas"]["OperationsPolicyRevisionListResponse"];
export type CreateExecutionPolicyRevisionRequest =
  components["schemas"]["CreateExecutionPolicyRevisionRequest"];
export type CreateOperationsPolicyRevisionRequest =
  components["schemas"]["CreateOperationsPolicyRevisionRequest"];
export type RestorePolicyRevisionRequest = components["schemas"]["RestorePolicyRevisionRequest"];
export type CurrentCedarPolicy = components["schemas"]["CurrentCedarPolicyResponse"];
export type CedarValidation = components["schemas"]["CedarValidationResponse"];
export type PublishCedarPolicyRequest = components["schemas"]["PublishCedarPolicyRequest"];
export type CedarSimulateSubject = components["schemas"]["SimulateSubject"];
export type PolicyDecision = components["schemas"]["PolicyDecisionResponse"];

export const runtimePolicyApi = {
  getExecution: (): Promise<ActiveExecutionPolicy> =>
    get<ActiveExecutionPolicy>("/runtime-policies/execution"),
  getOperations: (): Promise<ActiveOperationsPolicy> =>
    get<ActiveOperationsPolicy>("/runtime-policies/operations"),
  listExecutionRevisions: (limit = 20, offset = 0): Promise<ExecutionPolicyRevisionPage> =>
    get<ExecutionPolicyRevisionPage>("/runtime-policies/execution/revisions", { limit, offset }),
  listOperationsRevisions: (limit = 20, offset = 0): Promise<OperationsPolicyRevisionPage> =>
    get<OperationsPolicyRevisionPage>("/runtime-policies/operations/revisions", {
      limit,
      offset,
    }),
  createExecution: (body: CreateExecutionPolicyRevisionRequest): Promise<ActiveExecutionPolicy> =>
    post<ActiveExecutionPolicy>("/runtime-policies/execution/revisions", body),
  createOperations: (
    body: CreateOperationsPolicyRevisionRequest,
  ): Promise<ActiveOperationsPolicy> =>
    post<ActiveOperationsPolicy>("/runtime-policies/operations/revisions", body),
  restoreExecution: (
    revisionId: string,
    body: RestorePolicyRevisionRequest,
  ): Promise<ActiveExecutionPolicy> =>
    post<ActiveExecutionPolicy>(
      `/runtime-policies/execution/revisions/${encodeURIComponent(revisionId)}/restore`,
      body,
    ),
  restoreOperations: (
    revisionId: string,
    body: RestorePolicyRevisionRequest,
  ): Promise<ActiveOperationsPolicy> =>
    post<ActiveOperationsPolicy>(
      `/runtime-policies/operations/revisions/${encodeURIComponent(revisionId)}/restore`,
      body,
    ),
  /** Cedar 策略面：管理员与审计员可读；校验 / 发布 / 模拟仅管理员。 */
  getCedar: (): Promise<CurrentCedarPolicy> =>
    get<CurrentCedarPolicy>("/admin/runtime-policy/cedar"),
  validateCedar: (text: string): Promise<CedarValidation> =>
    post<CedarValidation>("/admin/runtime-policy/cedar/validate", { text }),
  publishCedar: (body: PublishCedarPolicyRequest): Promise<ActiveExecutionPolicy> =>
    post<ActiveExecutionPolicy>("/admin/runtime-policy/cedar/revisions", body),
  simulateCedar: (subject: CedarSimulateSubject): Promise<PolicyDecision> =>
    post<PolicyDecision>("/admin/runtime-policy/cedar/simulate", subject),
};
