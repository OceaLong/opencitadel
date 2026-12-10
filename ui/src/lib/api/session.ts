import { APPROVALS_CHANGED_EVENT, dispatchAppEvent } from "@/lib/events";

import { translate } from "@/i18n/translate";

import { createSSEStream, get, parseSSEStream, patch, post, type RequestOptions } from "./fetch";
import type {
  ChatParams,
  CreateSessionParams,
  ResourceBindingUpgrade,
  Session,
  SessionDetail,
  SessionEventsPage,
  SessionFile,
  SessionResourceBinding,
  SessionsData,
  SessionTokenUsageData,
  SSEEventData,
  SSEEventHandler,
  UpdateSessionConfigParams,
} from "./types";

type SessionDetailParams = {
  events_limit?: number;
};

function compactParams(
  params?: Record<string, string | number | boolean | undefined>,
): Record<string, string | number | boolean> | undefined {
  if (!params) return undefined;
  const out: Record<string, string | number | boolean> = {};
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) out[key] = value;
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

/**
 * 会话列表流式更新回调
 */
type SessionsStreamCallback = (sessions: Session[]) => void;

/**
 * 会话模块 API
 */
export const sessionApi = {
  /**
   * 获取会话列表
   *
   * @param q 可选的关键词，经 `q` 查询参数传给后端（ILIKE 标题/最新消息）。
   *          不传或空字符串时行为与原先一致（不带 q）。
   */
  getSessions: (q?: string): Promise<SessionsData> => {
    const query = q?.trim();
    return get<SessionsData>("/sessions", query ? { q: query } : undefined);
  },

  /**
   * 获取回收站（已软删除、可恢复）会话列表
   */
  getDeletedSessions: (): Promise<SessionsData> => {
    return get<SessionsData>("/sessions/deleted");
  },

  /**
   * 从回收站恢复会话
   */
  restoreSession: (sessionId: string): Promise<void> => {
    return post<void>(`/sessions/${sessionId}/restore`, {});
  },

  /**
   * 彻底清除回收站中的会话（不可恢复）
   */
  purgeSession: (sessionId: string): Promise<void> => {
    return post<void>(`/sessions/${sessionId}/purge`, {});
  },

  /**
   * 创建新会话
   */
  createSession: (params?: CreateSessionParams): Promise<Session> => {
    return post<Session>("/sessions", params || {});
  },

  /**
   * 流式订阅会话列表更新（SSE）
   *
   * 通过 /sessions/stream 端点建立 SSE 长连接，
   * 服务端定期推送完整的会话列表数据。
   *
   * 使用 AbortController 管理连接生命周期，调用返回的清理函数
   * 可以彻底中止底层 fetch 连接，避免连接泄漏。
   *
   * @param onSessions 每次收到新会话列表时的回调
   * @param onError    连接异常或流结束时的回调（可用于触发重连）
   * @returns 清理函数，调用后会彻底关闭连接
   */
  streamSessions: (
    onSessions: SessionsStreamCallback,
    onError?: (error: Error) => void,
    q?: string,
  ): (() => void) => {
    const controller = new AbortController();
    const query = q?.trim();
    // 后端 stream 端点把 `q` 当作 query 参数（非请求体），因此拼到 URL 上；
    // 不传/清空时行为不变（裸 URL + 空请求体）。
    const endpoint = query ? `/sessions/stream?q=${encodeURIComponent(query)}` : "/sessions/stream";

    const startStream = async () => {
      try {
        const stream = await createSSEStream(
          endpoint,
          {},
          {
            signal: controller.signal,
          },
        );

        await parseSSEStream(
          stream,
          (messageEvent) => {
            if (controller.signal.aborted) return;

            const data =
              typeof messageEvent.data === "string"
                ? JSON.parse(messageEvent.data)
                : messageEvent.data;

            // 服务端事件格式: event: sessions  data: { sessions: [...] }
            // 注意：部分事件可能没有 event: 行，此时 type 默认为 "message"
            // 因此只校验数据结构，不强制要求 type === "sessions"
            if (data?.sessions && Array.isArray(data.sessions)) {
              onSessions(data.sessions as Session[]);
            }
          },
          (error) => {
            if (!controller.signal.aborted && onError) {
              onError(error);
            }
          },
        );

        // 流正常结束（服务端关闭连接），通知上层以便重连
        if (!controller.signal.aborted && onError) {
          onError(new Error(translate("errors.sseStreamEnded")));
        }
      } catch (error) {
        if (!controller.signal.aborted && onError) {
          onError(
            error instanceof Error ? error : new Error(translate("errors.sseConnectionFailed")),
          );
        }
      }
    };

    startStream();

    // 返回清理函数：通过 abort 彻底中止底层 fetch 连接
    return () => {
      controller.abort();
    };
  },

  /**
   * 获取会话详情
   */
  getSession: (sessionId: string): Promise<Session> => {
    return get<Session>(`/sessions/${sessionId}`);
  },

  /**
   * 获取会话详情（含事件列表，与 chat 流式响应格式一致）
   * 若后端在 GET /sessions/:id 中返回 events 字段则一并返回
   */
  getSessionDetail: (sessionId: string, params?: SessionDetailParams): Promise<SessionDetail> => {
    return get<SessionDetail>(`/sessions/${sessionId}`, compactParams(params));
  },

  getSessionEvents: (
    sessionId: string,
    params?: {
      after?: string | null;
      before?: string | null;
      latest?: boolean;
      limit?: number;
    },
  ): Promise<SessionEventsPage> => {
    const search = new URLSearchParams();
    if (params?.after != null) search.set("after", String(params.after));
    if (params?.before != null) search.set("before", String(params.before));
    if (params?.latest != null) search.set("latest", String(params.latest));
    if (params?.limit != null) search.set("limit", String(params.limit));
    const suffix = search.toString() ? `?${search.toString()}` : "";
    return get<SessionEventsPage>(`/sessions/${sessionId}/events${suffix}`);
  },

  updateSessionConfig: (
    sessionId: string,
    params: UpdateSessionConfigParams,
  ): Promise<SessionDetail> => {
    return patch<SessionDetail>(`/sessions/${sessionId}`, params);
  },

  decideApproval: async (
    approvalId: string,
    decision: "approved" | "rejected" | "declined_with_feedback",
    feedback = "",
    options?: RequestOptions,
  ): Promise<{ run_id: string; approval_id: string; decision: string }> => {
    const result = await post<{ run_id: string; approval_id: string; decision: string }>(
      `/approval-batches/${approvalId}/commands/decide`,
      { decision, feedback },
      options,
    );
    // 决策成功后通知顶栏角标/通知铃立即刷新（后端会同步把关联通知标记已读），
    // 与 auth-events 一样在 api 封装层做副作用，覆盖所有调用方。
    if (!options?.signal?.aborted) dispatchAppEvent(APPROVALS_CHANGED_EVENT);
    return result;
  },

  getResourceBindings: (sessionId: string): Promise<SessionResourceBinding[]> => {
    return get<SessionResourceBinding[]>(`/sessions/${sessionId}/resource-bindings`);
  },

  getAvailableResourceVersions: (
    sessionId: string,
    resourceKind: "knowledge_base",
  ): Promise<SessionResourceBinding[]> => {
    return get<SessionResourceBinding[]>(
      `/sessions/${sessionId}/resource-bindings/${resourceKind}/available-versions`,
    );
  },

  upgradeResourceBinding: (
    sessionId: string,
    resourceKind: "knowledge_base",
    targetVersionId: string,
  ): Promise<ResourceBindingUpgrade> => {
    return post<ResourceBindingUpgrade>(
      `/sessions/${sessionId}/resource-bindings/${resourceKind}/upgrade`,
      { target_version_id: targetVersionId },
    );
  },

  /**
   * 发起聊天请求（SSE 流式）
   * @param sessionId 会话 ID
   * @param params 聊天参数
   * @param onEvent 事件处理器
   * @param onError 错误处理器
   * @returns 清理函数
   */
  chat: (
    sessionId: string,
    params: ChatParams,
    onEvent: SSEEventHandler,
    onError?: (error: Error) => void,
  ): (() => void) => {
    const controller = new AbortController();

    const startStream = async () => {
      try {
        const stream = await createSSEStream(`/sessions/${sessionId}/chat`, params, {
          signal: controller.signal,
          // 流式连接需要很长时间，设置为 5 分钟超时
          timeout: 5 * 60 * 1000,
        });

        await parseSSEStream(
          stream,
          (messageEvent) => {
            if (controller.signal.aborted) return;

            // messageEvent.data 已经在 parseSSEStream 中解析为对象
            const data =
              typeof messageEvent.data === "string"
                ? JSON.parse(messageEvent.data)
                : messageEvent.data;

            onEvent({
              type: messageEvent.type as SSEEventData["type"],
              data,
            } as SSEEventData);
          },
          (error) => {
            if (!controller.signal.aborted && onError) {
              onError(error);
            }
          },
        );

        // 流正常结束（服务端关闭连接），通知上层以便重连或状态恢复
        if (!controller.signal.aborted && onError) {
          onError(new Error("SSE_STREAM_END"));
        }
      } catch (error) {
        // 忽略 AbortError，这是正常的连接中止
        if (error instanceof Error && error.name === "AbortError") {
          return;
        }
        if (!controller.signal.aborted && onError) {
          onError(
            error instanceof Error ? error : new Error(translate("errors.chatStreamStartFailed")),
          );
        }
      }
    };

    startStream();

    // 返回清理函数：通过 AbortController 中止连接
    return () => {
      controller.abort();
    };
  },

  /**
   * 停止会话
   */
  stopSession: (sessionId: string): Promise<void> => {
    return post<void>(`/sessions/${sessionId}/stop`, {});
  },

  /**
   * 删除会话
   */
  deleteSession: (sessionId: string): Promise<void> => {
    return post<void>(`/sessions/${sessionId}/delete`, {});
  },

  /**
   * 清除未读消息数
   */
  clearUnreadMessageCount: (sessionId: string): Promise<void> => {
    return post<void>(`/sessions/${sessionId}/clear-unread-message-count`, {});
  },

  /**
   * 获取会话 Token 用量明细
   */
  getTokenUsage: (sessionId: string): Promise<SessionTokenUsageData> => {
    return get<SessionTokenUsageData>(`/sessions/${sessionId}/token-usage`);
  },

  /**
   * 获取会话文件列表
   */
  getSessionFiles: (sessionId: string): Promise<SessionFile[]> => {
    return get<SessionFile[]>(`/sessions/${sessionId}/files`);
  },
};
