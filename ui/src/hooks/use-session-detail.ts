"use client";

import { useCallback, useEffect, useRef } from "react";
import { useTranslations } from "next-intl";

import { useSessionEventLog } from "@/hooks/use-session-event-log";
import { useSessionMeta } from "@/hooks/use-session-meta";
import {
  type SessionStreamStatus,
  type StreamingText,
  useSessionStreams,
} from "@/hooks/use-session-streams";
import type {
  SessionDetail,
  SessionFile,
  SSEEventData,
  UpdateSessionConfigParams,
} from "@/lib/api/types";

export type UseSessionDetailResult = {
  session: SessionDetail | null;
  files: SessionFile[];
  events: SSEEventData[];
  loading: boolean;
  loadingEarlier: boolean;
  hasEarlierHistory: boolean;
  error: Error | null;
  refresh: () => Promise<void>;
  loadEarlierEvents: () => Promise<void>;
  refreshFiles: () => Promise<void>;
  sendMessage: (
    message: string,
    attachmentIds: string[],
    options?: {
      model_id?: string;
      skill_id?: string;
      thinking_enabled?: boolean;
      mode?: import("@/lib/api/types").SessionMode;
    },
  ) => Promise<void>;
  resumeAfterExternalCommand: () => void;
  updateSessionConfig: (params: UpdateSessionConfigParams) => Promise<void>;
  admissionPending?: boolean;
  admissionRevision?: number;
  streaming: boolean;
  streamStatus: SessionStreamStatus;
  streamError: Error | null;
  streamingText?: StreamingText;
};

/**
 * 任务详情：组合 meta / event log / streams 子 hook。
 */
export function useSessionDetail(
  sessionId: string | null,
  initialSkipEmptyStream?: boolean,
): UseSessionDetailResult {
  const t = useTranslations("sessionDetail");
  const resetStreamsRef = useRef<(() => void) | null>(null);
  const markSessionMissingRef = useRef<(() => void) | null>(null);
  const setErrorRef = useRef<((err: Error | null) => void) | null>(null);
  const resetMetaRef = useRef<(() => void) | null>(null);
  const resetEventsRef = useRef<(() => void) | null>(null);
  const refreshRef = useRef<(() => Promise<void>) | null>(null);

  const handleSessionMissing = useCallback(
    (err: unknown) => {
      markSessionMissingRef.current?.();
      resetStreamsRef.current?.();
      resetMetaRef.current?.();
      setErrorRef.current?.(err instanceof Error ? err : new Error(t("sessionNotFound")));
    },
    [t],
  );

  const {
    session,
    files,
    loading,
    error,
    setError,
    refreshMeta,
    refreshFiles,
    updateSessionConfig,
    applySessionPatch,
    resetMeta,
  } = useSessionMeta(sessionId, handleSessionMissing);

  const {
    events,
    appendEvent,
    loadEventsPage,
    syncMissingEvents,
    loadEarlierEvents: loadEarlier,
    loadingEarlier,
    hasEarlierHistory,
    initialEventsLoaded,
    lastEventIdRef,
    resetEvents,
  } = useSessionEventLog(sessionId);

  const refresh = useCallback(async () => {
    await Promise.all([refreshMeta(), loadEventsPage()]);
  }, [refreshMeta, loadEventsPage]);

  const reconnect = useCallback(async () => {
    await refreshMeta();
    try {
      await syncMissingEvents();
    } catch {
      await loadEventsPage();
    }
  }, [refreshMeta, syncMissingEvents, loadEventsPage]);

  const streams = useSessionStreams({
    sessionId,
    sessionStatus: session?.status,
    appendEvent,
    onSessionMissing: handleSessionMissing,
    applySessionPatch,
    setError,
    lastEventIdRef,
    initialEventsLoaded,
    skipEmptyStream: initialSkipEmptyStream,
    onReconnect: reconnect,
  });

  useEffect(() => {
    setErrorRef.current = setError;
    resetMetaRef.current = resetMeta;
    resetEventsRef.current = resetEvents;
    refreshRef.current = refresh;
    resetStreamsRef.current = streams.resetStreams;
    markSessionMissingRef.current = streams.markSessionMissing;
  });

  const loadEarlierEvents = useCallback(async () => {
    await loadEarlier();
  }, [loadEarlier]);

  useEffect(() => {
    if (!sessionId) {
      resetMetaRef.current?.();
      resetEventsRef.current?.();
      resetStreamsRef.current?.();
      return;
    }
    resetEventsRef.current?.();
    void refreshRef.current?.();
    return () => {
      resetStreamsRef.current?.();
    };
  }, [sessionId]);

  return {
    session,
    files,
    events,
    loading,
    loadingEarlier,
    hasEarlierHistory,
    error,
    refresh,
    loadEarlierEvents,
    refreshFiles,
    sendMessage: streams.sendMessage,
    resumeAfterExternalCommand: streams.resumeAfterExternalCommand,
    updateSessionConfig,
    admissionPending: streams.admissionPending,
    admissionRevision: streams.admissionRevision,
    streaming: streams.streaming,
    streamStatus: streams.streamStatus,
    streamError: streams.streamError,
    streamingText: streams.streamingText,
  };
}
