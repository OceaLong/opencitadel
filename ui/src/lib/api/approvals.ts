import { APPROVALS_CHANGED_EVENT, dispatchAppEvent } from "@/lib/events";

import { get, post, type RequestOptions } from "./fetch";
import type { components } from "./generated/schema";

export type ApprovalInboxItem = components["schemas"]["ApprovalInboxItem"];
export type ApprovalInboxResponse = components["schemas"]["ApprovalInboxResponse"];
export type BatchDecisionRequest = components["schemas"]["BatchDecisionRequest"];
export type BatchDecisionResult = components["schemas"]["BatchDecisionResult"];
export type DecideApprovalBatchResponse = components["schemas"]["DecideApprovalBatchResponse"];
export type ApprovalVerdict = BatchDecisionRequest["decision"];

/** GET /api/approvals 支持的 status 过滤值。 */
export type ApprovalInboxStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "declined_with_feedback"
  | "cancelled"
  | "expired";

/** 同一 batch_id 的审批（同一轮模型调用里需要批准的多个工具调用）。 */
export type ApprovalBatch = {
  batchId: string;
  runId: string;
  items: ApprovalInboxItem[];
};

/**
 * 按 batch_id 聚合收件箱条目，保持首次出现的顺序；没有 batch_id 的单条审批不参与聚合。
 */
export function groupApprovalBatches(items: readonly ApprovalInboxItem[]): ApprovalBatch[] {
  const batches = new Map<string, ApprovalBatch>();
  for (const item of items) {
    if (!item.batch_id) continue;
    const batch = batches.get(item.batch_id);
    if (batch) batch.items.push(item);
    else batches.set(item.batch_id, { batchId: item.batch_id, runId: item.run_id, items: [item] });
  }
  return [...batches.values()];
}

export const approvalsApi = {
  /**
   * 审批收件箱列表（跨会话）。status 缺省时返回全部状态。
   * 单条决策复用 sessionApi.decideApproval（POST /approval-batches/{id}/commands/decide）。
   */
  list: (
    params: {
      status?: ApprovalInboxStatus;
      limit?: number;
      offset?: number;
      /** root_run：同一根 Run（含委派子 Run）的审批相邻。 */
      groupBy?: "root_run";
    } = {},
    options?: RequestOptions,
  ): Promise<ApprovalInboxResponse> => {
    const query = new URLSearchParams();
    if (params.status) query.set("status", params.status);
    if (params.limit !== undefined) query.set("limit", String(params.limit));
    if (params.offset !== undefined) query.set("offset", String(params.offset));
    if (params.groupBy) query.set("group_by", params.groupBy);
    const encoded = query.toString();
    return get<ApprovalInboxResponse>(
      `/approvals${encoded ? `?${encoded}` : ""}`,
      undefined,
      options,
    );
  },

  /** 一个批次里仍待决的审批（逐页读取 pending 收件箱后按 batch_id + run_id 过滤）。 */
  pendingBatch: async (
    batchId: string,
    runId: string,
    options?: RequestOptions,
  ): Promise<ApprovalInboxItem[]> => {
    const items: ApprovalInboxItem[] = [];
    for (let offset = 0; ; offset += 200) {
      const page = await approvalsApi.list({ status: "pending", limit: 200, offset }, options);
      items.push(
        ...page.items.filter((item) => item.batch_id === batchId && item.run_id === runId),
      );
      if (page.items.length < 200 || options?.signal?.aborted) return items;
    }
  },

  /**
   * 一次提交批次内逐项决定（POST /approval-batches/{batch_id}/commands/decide-batch）。
   * 服务端逐项返回 applied / subject_changed / not_pending，其余项原子提交。
   */
  decideBatch: async (
    batchId: string,
    decisions: BatchDecisionRequest[],
    options?: RequestOptions,
  ): Promise<DecideApprovalBatchResponse> => {
    const result = await post<DecideApprovalBatchResponse>(
      `/approval-batches/${batchId}/commands/decide-batch`,
      { decisions },
      options,
    );
    if (!options?.signal?.aborted) dispatchAppEvent(APPROVALS_CHANGED_EVENT);
    return result;
  },
};
