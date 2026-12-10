import type { SSEEventData } from "@/lib/api/types";

/**
 * Display-only buffer of model text streamed before the formal result lands.
 * `seq` is per activity attempt (-1 = nothing seen) and restarts after a reset.
 */
export type StreamingText = {
  activityId: string | null;
  seq: number;
  text: string;
  /** A delta was skipped; shown as partial until the formal result replaces it. */
  incomplete?: boolean;
  /** Tool names announced by `tool_calls_started` (arguments are never sent). */
  toolCalls?: string;
};

export const EMPTY_STREAMING_TEXT: StreamingText = { activityId: null, seq: -1, text: "" };

export function reduceStreamingText(state: StreamingText, event: SSEEventData): StreamingText {
  // The model step is over once a tool runs: the announced tool names are stale.
  if (event.type === "tool") return state.toolCalls ? { ...state, toolCalls: undefined } : state;
  if (event.type !== "resource_build") return state;
  const data = event.data;
  if (
    data.activity_id === state.activityId &&
    state.toolCalls &&
    (data.status === "completed" || data.status === "failed" || data.status === "cancelled")
  )
    return { ...state, toolCalls: undefined };
  if (
    data.kind !== "text_delta" &&
    data.kind !== "stream_reset" &&
    data.kind !== "tool_calls_started"
  )
    return state;
  // A different activity is a new attempt/step: its predecessor's buffer is dropped.
  const base =
    state.activityId === data.activity_id
      ? state
      : { ...EMPTY_STREAMING_TEXT, activityId: data.activity_id };
  if (data.kind === "stream_reset")
    return { ...EMPTY_STREAMING_TEXT, activityId: data.activity_id };
  if (data.kind === "tool_calls_started") return { ...base, toolCalls: data.message };
  const { seq, text } = data;
  if (typeof seq !== "number" || typeof text !== "string" || seq <= base.seq) return base;
  return {
    ...base,
    seq,
    text: base.text + text,
    incomplete: base.incomplete || seq !== base.seq + 1 || undefined,
  };
}

const LIVE_STEP_STATUSES = ["new", "queued", "running"];

/** Announced tool names, hidden once the formal step of that model activity is terminal. */
export function liveToolCallNames(
  state: StreamingText | undefined,
  steps: ReadonlyArray<{ activity_id?: string | null; status: string }>,
): string | undefined {
  if (!state?.toolCalls || !state.activityId) return undefined;
  const own = steps.filter((step) => step.activity_id === state.activityId);
  return own.some((step) => !LIVE_STEP_STATUSES.includes(step.status))
    ? undefined
    : state.toolCalls;
}
