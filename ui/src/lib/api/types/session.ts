import type { InferenceModel } from "../inference";
import type { SessionStatus, ToolEventStatus } from "./common";
import type { SkillSummary } from "./skills";

// ==================== 会话模块类型 ====================

/**
 * 会话信息
 */
export type Session = {
  session_id: string;
  title: string;
  latest_message: string;
  latest_message_at: string;
  status: SessionStatus;
  unread_message_count: number;
  mode?: SessionMode;
  resource_bindings?: SessionResourceBinding[];
};

/**
 * 会话列表响应
 */
export type SessionsData = {
  sessions: Session[];
};

/**
 * 创建会话请求参数
 */
export type SessionMode = "ask" | "agent";

/** A bound skill; at most one per session is primary (its full text is inlined). */
export type SkillBinding = {
  skill_id: string;
  primary?: boolean;
};

export type CreateSessionParams = {
  title?: string;
  model_id?: string;
  skill_id?: string;
  /** The whole binding set; omit to keep it unchanged. */
  skill_bindings?: SkillBinding[];
  thinking_enabled?: boolean;
  knowledge_base_id?: string;
  knowledge_base_version_id?: string;
  mode?: SessionMode;
  operator_scope?: "owned" | "third_party_saas";
  operator_domains?: string[];
};

export type ResourceKind = "knowledge_base";

export type SessionResourceBinding = {
  binding_id: string;
  resource_kind: ResourceKind;
  resource_id: string;
  version_id: string;
  is_current: boolean;
  supersedes_binding_id?: string | null;
};

export type ResourceBindingUpgrade = {
  old_binding_id: string;
  new_binding_id: string;
  current_version_id: string;
};

/**
 * 聊天消息
 */
export type ChatMessage = {
  role: "user" | "assistant" | "system";
  message: string;
  attachments?: Array<{
    file_id: string;
    filename: string;
    size?: number;
  }>;
  /** Immutable turn snapshot; never derived from the current session pin. */
  resource_bindings?: SessionResourceBinding[];
};

type ChatCursor = {
  event_id?: string;
};

type ChatTurnParams = ChatCursor & {
  message: string;
  request_id: string;
  attachments?: string[];
  model_id?: string;
  skill_id?: string;
  thinking_enabled?: boolean;
  mode?: SessionMode;
};

type ChatResumeParams = ChatCursor & {
  message?: never;
  request_id?: never;
  attachments?: never;
  model_id?: never;
  skill_id?: never;
  thinking_enabled?: never;
  mode?: never;
};

/** A new turn is idempotent; a resume stream carries only its cursor. */
export type ChatParams = ChatTurnParams | ChatResumeParams;

/**
 * 会话详情（含事件列表，与 chat 流式响应格式一致）
 */
export type TokenUsageSummary = {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  estimated_cost_usd: number;
  call_count: number;
};

export type TokenUsageRecord = {
  id: string;
  agent: string;
  step: string;
  model_id: string | null;
  model_name: string;
  call_type: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  created_at: string;
};

export type SessionTokenUsageData = {
  summary: TokenUsageSummary;
  records: TokenUsageRecord[];
};

export type SessionDetail = Session & {
  events?: SSEEventData[];
  events_next_cursor?: string | null;
  model_id?: string | null;
  skill_id?: string | null;
  /** Primary first-class binding plus the skills the model may load (P3-11). */
  skill_bindings?: SkillBinding[];
  thinking_enabled?: boolean;
  model?: InferenceModel | null;
  skill?: SkillSummary | null;
  token_usage?: TokenUsageSummary | null;
  mode?: SessionMode;
  operator_scope?: string | null;
  operator_domains?: string[];
  resource_bindings?: SessionResourceBinding[];
};

export type UpdateSessionConfigParams = {
  model_id?: string;
  skill_id?: string;
  skill_bindings?: SkillBinding[];
  thinking_enabled?: boolean;
  operator_domains?: string[];
};

/**
 * 工具调用事件
 */
export type ToolEvent = {
  tool_call_id?: string;
  name: string;
  function: string;
  args: Record<string, unknown>;
  content?: unknown;
  status?: ToolEventStatus;
  started_at?: number | string | null;
  ended_at?: number | string | null;
  duration_ms?: number | null;
  error?: string | null;
  span_id?: string | null;
  parent_span_id?: string | null;
};

/**
 * SSE 事件类型
 */
export type EventVisibility = "user";
type EventChannel = "ui";

export type EventMeta = {
  /** Public projection identity supplied by the authenticated transport, never inferred from event IDs. */
  run_id?: string;
  event_id?: string;
  schema_version: number;
  visibility: EventVisibility;
  channel: EventChannel;
  persist: boolean;
  created_at: number;
};

export type SSEEventType =
  | "message"
  | "session_status"
  | "tool"
  | "done"
  | "error"
  | "approval"
  | "ask"
  | "resource_build";

/**
 * 澄清（ask）事件数据：独立于审批的公共事件。
 *
 * - pending：等待用户点选推荐选项；
 * - resolved / declined：用户已选择 / 已拒绝（携带 choice）；
 * - expired：超时未选择。
 */
type AskEventBase = { ask_id: string } & EventMeta;

/** MCP 输入请求（elicitation）字段：仅平面原始类型（服务端文本已脱敏、截断）。 */
export type InputRequestField = {
  type: "string" | "number" | "integer" | "boolean" | "array";
  title?: string;
  description?: string;
  format?: "email" | "date" | "date-time";
  enum?: string[];
  items?: { type: "string"; enum: string[] };
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
  minItems?: number;
  maxItems?: number;
  default?: string | number | boolean | string[];
};

export type InputRequestSchema = {
  type: "object";
  properties: Record<string, InputRequestField>;
  required?: string[];
};

export type InputRequestAnswer = {
  action: "accept" | "decline" | "cancel";
  content?: Record<string, string | number | boolean | string[]> | null;
};

export type AskEventData =
  | (AskEventBase & {
      status: "pending";
      question: string;
      choices: string[];
      tool_name?: string;
      subject_activity_id?: string;
      /** "mcp_input"：MCP 服务端发起的输入请求，经输入请求接口应答（非审批）。 */
      source?: "mcp_input";
      server?: string;
      requested_schema?: InputRequestSchema;
      expires_at?: string;
    })
  | (AskEventBase & { status: "resolved" | "declined"; choice: string; action?: string })
  | (AskEventBase & { status: "expired" });

export type PendingAskEventData = Extract<AskEventData, { status: "pending" }>;

/**
 * SSE 事件数据
 *
 * 手写联合,无法迁移到生成 schema:后端 OpenAPI 导出把事件正文收敛为
 * `ExecutionEventResponse.payload: { [key: string]: unknown }`(见
 * generated/schema.d.ts),丢失了按 type 的判别信息。若后端未来把各事件
 * payload 纳入 OpenAPI 判别联合,再迁移此处。
 */
export type SSEEventData =
  | { type: "message"; data: ChatMessage & EventMeta }
  | {
      type: "session_status";
      data: {
        status: SessionStatus;
        reason?: string | null;
        code?: string | null;
      } & EventMeta;
    }
  | { type: "tool"; data: ToolEvent & EventMeta }
  | { type: "done"; data: Record<string, unknown> & EventMeta }
  | {
      type: "error";
      data: {
        error: string;
        code?: string | null;
        incident_id?: string | null;
        retryable?: boolean | null;
      } & EventMeta;
    }
  | {
      type: "approval";
      data: {
        approval_id: string;
        kind: "tool";
        payload: Record<string, unknown> & {
          tool_name?: string;
          note?: string;
        };
        options: Array<"approve" | "reject">;
      } & EventMeta;
    }
  | { type: "ask"; data: AskEventData }
  | {
      type: "resource_build";
      data: {
        activity_id: string;
        kind: string;
        phase?: string | null;
        status?: string | null;
        progress: number;
        message: string;
        /** Streamed model text (`kind: "text_delta"`): per-attempt order and one bounded slice. */
        seq?: number;
        text?: string;
      } & EventMeta;
    };

/**
 * SSE 事件处理器
 */
export type SSEEventHandler = (event: SSEEventData) => void;

export type SessionEventsPage = {
  events: SSEEventData[];
  next_cursor?: string | null;
  prev_cursor?: string | null;
  has_earlier?: boolean;
};
