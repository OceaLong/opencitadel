// @vitest-environment jsdom

import { act, useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SSEEventData } from "@/lib/api/types";

import { renderComponent } from "@/test-utils/render";

const mocks = vi.hoisted(() => ({
  chat: vi.fn(),
  translate: vi.fn((key: string) => key),
}));

vi.mock("next-intl", () => ({
  useTranslations: () => mocks.translate,
}));

vi.mock("@/lib/api/session", () => ({
  sessionApi: {
    chat: mocks.chat,
  },
}));

import { liveToolCallNames } from "@/lib/session-events/streaming-text";

import { reduceStreamingText, useSessionStreams } from "./use-session-streams";

type VolatileCallbacks = {
  appendEvent: (event: SSEEventData) => boolean;
  onSessionMissing: (error: unknown) => void;
  applySessionPatch: () => void;
  setError: () => void;
  onReconnect: () => Promise<void>;
};

const lastEventIdRef = { current: "10" as string | null };

function makeCallbacks(): VolatileCallbacks {
  return {
    appendEvent: () => true,
    onSessionMissing: () => undefined,
    applySessionPatch: () => undefined,
    setError: () => undefined,
    onReconnect: async () => undefined,
  };
}

function Harness({
  callbacks,
  status = "running",
}: {
  callbacks: VolatileCallbacks;
  status?: "running" | "waiting";
}) {
  const streams = useSessionStreams({
    sessionId: "session-1",
    sessionStatus: status,
    appendEvent: callbacks.appendEvent,
    onSessionMissing: callbacks.onSessionMissing,
    applySessionPatch: callbacks.applySessionPatch,
    setError: callbacks.setError,
    lastEventIdRef,
    initialEventsLoaded: true,
    onReconnect: callbacks.onReconnect,
  });
  useEffect(() => {
    currentStreams = streams;
    return () => {
      currentStreams = null;
    };
  }, [streams]);
  return null;
}

let currentStreams: ReturnType<typeof useSessionStreams> | null = null;

describe("useSessionStreams empty stream lifecycle", () => {
  const cleanups: Array<ReturnType<typeof vi.fn>> = [];

  beforeEach(() => {
    vi.useFakeTimers();
    cleanups.length = 0;
    mocks.chat.mockImplementation(() => {
      const cleanup = vi.fn();
      cleanups.push(cleanup);
      return cleanup;
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
    currentStreams = null;
    document.body.replaceChildren();
  });

  it("keeps one connection when only callback identities change", async () => {
    const firstCallbacks = makeCallbacks();
    const { root, unmount } = await renderComponent(<Harness callbacks={firstCallbacks} />);

    await act(async () => {
      vi.advanceTimersByTime(0);
    });
    expect(mocks.chat).toHaveBeenCalledTimes(1);
    expect(cleanups[0]).not.toHaveBeenCalled();

    await act(async () => {
      root.render(<Harness callbacks={makeCallbacks()} />);
    });
    await act(async () => {
      vi.advanceTimersByTime(0);
    });

    expect(mocks.chat).toHaveBeenCalledTimes(1);
    expect(cleanups[0]).not.toHaveBeenCalled();

    await unmount();
    expect(cleanups[0]).toHaveBeenCalledTimes(1);
  });

  it("resumes a durable event stream after an approval command", async () => {
    const callbacks = makeCallbacks();
    const { unmount } = await renderComponent(<WaitingHarness callbacks={callbacks} />);

    await act(async () => {
      vi.advanceTimersByTime(0);
    });
    expect(mocks.chat).toHaveBeenCalledTimes(1);

    await act(async () => {
      currentStreams?.resumeAfterExternalCommand();
    });

    expect(mocks.chat).toHaveBeenCalledTimes(2);
    expect(cleanups[0]).toHaveBeenCalledOnce();
    expect(mocks.chat.mock.calls[1][1]).toEqual({ event_id: "10" });
    await unmount();
  });
});

function WaitingHarness({ callbacks }: { callbacks: VolatileCallbacks }) {
  const streams = useSessionStreams({
    sessionId: "session-1",
    sessionStatus: "waiting",
    appendEvent: callbacks.appendEvent,
    onSessionMissing: callbacks.onSessionMissing,
    applySessionPatch: callbacks.applySessionPatch,
    setError: callbacks.setError,
    lastEventIdRef,
    initialEventsLoaded: true,
    onReconnect: callbacks.onReconnect,
  });
  useEffect(() => {
    currentStreams = streams;
    return () => {
      currentStreams = null;
    };
  }, [streams]);
  return null;
}

it("maintains a waiting subscription and accepts external approval resume", async () => {
  vi.useFakeTimers();
  const cleanup = vi.fn();
  mocks.chat.mockReturnValue(cleanup);
  const patch = vi.fn();
  const callbacks = { ...makeCallbacks(), applySessionPatch: patch };
  const { unmount } = await renderComponent(<Harness callbacks={callbacks} status="waiting" />);
  await act(async () => {
    vi.advanceTimersByTime(0);
  });
  expect(mocks.chat).toHaveBeenCalledTimes(1);
  const onEvent = mocks.chat.mock.calls[0][2] as (event: SSEEventData) => void;
  await act(async () => {
    onEvent({
      type: "session_status",
      data: { status: "running", event_id: "opaque-resumed", persist: true },
    } as SSEEventData);
  });
  expect(patch).toHaveBeenLastCalledWith({ status: "running" });
  expect(currentStreams?.streaming).toBe(true);
  await unmount();
  vi.useRealTimers();
  vi.clearAllMocks();
});
it("new send invalidates current-run authority until its persisted stream establishes the run", async () => {
  mocks.chat.mockReturnValue(() => {});
  const result = await renderComponent(<Harness callbacks={makeCallbacks()} status="waiting" />);
  await act(async () => currentStreams!.sendMessage("new turn", []));
  expect(mocks.chat.mock.calls.at(-1)?.[1].request_id).toBeTruthy();
  expect(currentStreams!.admissionPending).toBe(true);
  const onEvent = mocks.chat.mock.calls.at(-1)![2];
  await act(async () =>
    onEvent({
      type: "message",
      data: { role: "user", message: "new turn", run_id: "R2", event_id: "created", persist: true },
    }),
  );
  expect(currentStreams!.admissionPending).toBe(false);
  await result.unmount();
});

it("retry resume stops generation only for the accepted current persisted waiting fact", async () => {
  vi.useFakeTimers();
  mocks.chat.mockReturnValue(() => {});
  const accept = vi.fn(() => true);
  const result = await renderComponent(
    <Harness callbacks={{ ...makeCallbacks(), appendEvent: accept }} />,
  );
  await act(async () => vi.advanceTimersByTime(0));
  const emit = async (type: string, data: Record<string, unknown>) =>
    act(async () => mocks.chat.mock.calls.at(-1)![2]({ type, data }));
  await emit("error", { retryable: true, run_id: "current", persist: true });
  await emit("session_status", { status: "running", run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(true);
  await emit("approval", { run_id: "old", persist: true });
  expect(currentStreams!.streaming).toBe(true);
  await emit("approval", { run_id: "current", persist: false });
  expect(currentStreams!.streaming).toBe(true);
  accept.mockReturnValueOnce(false);
  await emit("approval", { run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(true);
  await emit("approval", { run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(false);
  await emit("session_status", { status: "running", run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(true);
  await result.unmount();
  vi.useRealTimers();
  vi.clearAllMocks();
});

it("an MCP input request on the active run keeps it streaming; a clarification ends it", async () => {
  vi.useFakeTimers();
  mocks.chat.mockReturnValue(() => {});
  const result = await renderComponent(<Harness callbacks={makeCallbacks()} />);
  await act(async () => vi.advanceTimersByTime(0));
  const emit = async (type: string, data: Record<string, unknown>) =>
    act(async () => mocks.chat.mock.calls.at(-1)![2]({ type, data }));
  await emit("session_status", { status: "running", run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(true);
  await emit("ask", {
    ask_id: "req-1",
    status: "pending",
    source: "mcp_input",
    run_id: "current",
    persist: true,
  });
  expect(currentStreams!.streaming).toBe(true);
  await emit("ask", { ask_id: "ask-2", status: "pending", run_id: "current", persist: true });
  expect(currentStreams!.streaming).toBe(false);
  await result.unmount();
  vi.useRealTimers();
  vi.clearAllMocks();
});

const progress = (data: Record<string, unknown>) =>
  ({
    type: "resource_build",
    data: { activity_id: "A1", progress: 0, message: "", phase: "model_response", ...data },
  }) as unknown as SSEEventData;
const delta = (seq: number, text: string, activity = "A1") =>
  progress({ activity_id: activity, kind: "text_delta", seq, text });

describe("streaming text", () => {
  it("renders text_delta incrementally in order and clears buffer on stream_reset", async () => {
    vi.useFakeTimers();
    mocks.chat.mockReturnValue(() => {});
    const result = await renderComponent(<Harness callbacks={makeCallbacks()} />);
    const emit = async (ev: SSEEventData) => act(async () => mocks.chat.mock.calls.at(-1)![2](ev));
    await act(async () => vi.advanceTimersByTime(0));
    await emit(delta(0, "你好"));
    await emit(delta(1, "！"));
    expect(currentStreams!.streamingText.text).toBe("你好！");
    await emit(progress({ kind: "stream_reset" }));
    expect(currentStreams!.streamingText.text).toBe("");
    await emit(delta(0, "重"));
    expect(currentStreams!.streamingText.text).toBe("重");
    await emit({
      type: "message",
      data: { role: "assistant", message: "重来", event_id: "m", persist: true },
    } as unknown as SSEEventData);
    expect(currentStreams!.streamingText.text).toBe("");
    await result.unmount();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it.each([
    ["done", { type: "done", data: { event_id: "e", persist: true } }],
    ["error", { type: "error", data: { error: "boom", retryable: true, event_id: "e" } }],
    [
      "non-running session_status",
      { type: "session_status", data: { status: "waiting", event_id: "e", persist: true } },
    ],
  ])("clears the buffer on %s", async (_name, terminal) => {
    vi.useFakeTimers();
    mocks.chat.mockReturnValue(() => {});
    const result = await renderComponent(<Harness callbacks={makeCallbacks()} />);
    await act(async () => vi.advanceTimersByTime(0));
    const emit = async (ev: unknown) => act(async () => mocks.chat.mock.calls.at(-1)![2](ev));
    await emit(delta(0, "partial"));
    expect(currentStreams!.streamingText.text).toBe("partial");
    await emit(terminal);
    expect(currentStreams!.streamingText.text).toBe("");
    await result.unmount();
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it("ignores out-of-order delta", () => {
    let state = reduceStreamingText({ activityId: null, seq: -1, text: "" }, delta(0, "a"));
    state = reduceStreamingText(state, delta(2, "c"));
    state = reduceStreamingText(state, delta(1, "b"));
    state = reduceStreamingText(state, delta(2, "c"));
    expect(state.text).toBe("ac");
    expect(state.seq).toBe(2);
    expect(state.incomplete).toBe(true);
  });

  it("drops a failed attempt's buffer when a new activity starts", () => {
    let state = reduceStreamingText({ activityId: null, seq: -1, text: "" }, delta(0, "old"));
    state = reduceStreamingText(state, delta(0, "new", "A2"));
    expect(state).toMatchObject({ activityId: "A2", text: "new", seq: 0 });
    expect(state.incomplete).toBeUndefined();
  });

  it("drops announced tool names once the activity completes or a tool event arrives", () => {
    const announced = reduceStreamingText(
      { activityId: null, seq: -1, text: "" },
      progress({ kind: "tool_calls_started", message: "search" }),
    );
    const done = reduceStreamingText(announced, progress({ kind: "step", status: "completed" }));
    expect(done.toolCalls).toBeUndefined();
    const other = reduceStreamingText(
      announced,
      progress({ activity_id: "A9", kind: "step", status: "completed" }),
    );
    expect(other.toolCalls).toBe("search");
    const sameKept = reduceStreamingText(announced, progress({ kind: "step", status: "started" }));
    expect(sameKept.toolCalls).toBe("search");
    const tool = reduceStreamingText(announced, {
      type: "tool",
      data: { tool_call_id: "t", status: "calling" },
    } as unknown as SSEEventData);
    expect(tool.toolCalls).toBeUndefined();
  });

  it("hides tool names when the formal model step is terminal", () => {
    const state = { activityId: "A1", seq: 0, text: "", toolCalls: "search" };
    expect(liveToolCallNames(state, [{ activity_id: "A1", status: "running" }])).toBe("search");
    expect(liveToolCallNames(state, [])).toBe("search");
    expect(liveToolCallNames(state, [{ activity_id: "A1", status: "completed" }])).toBeUndefined();
    expect(liveToolCallNames(state, [{ activity_id: "A1", status: "failed" }])).toBeUndefined();
  });

  it("records tool names from tool_calls_started", () => {
    const state = reduceStreamingText(
      { activityId: null, seq: -1, text: "" },
      progress({ kind: "tool_calls_started", message: "search, fetch" }),
    );
    expect(state.toolCalls).toBe("search, fetch");
  });
});
