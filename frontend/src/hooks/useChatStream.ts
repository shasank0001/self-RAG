import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useMemo, useRef } from "react";

import { useSSE } from "@/hooks/useSSE";
import { ApiError } from "@/lib/api/client";
import { useChatStore } from "@/store/chatStore";
import type {
  Citation,
  ExecutionEvent,
  MessageRecord,
  RetrievalFilters,
  StreamDonePayload,
  StreamErrorPayload,
  ThinkingStep,
  VerificationMode,
} from "@/types/chat";

export type SendMessageArgs = {
  sessionId: string;
  message: string;
  binIds: string[];
  retrievalFilters?: RetrievalFilters;
  verificationMode?: VerificationMode;
  cursor?: string | null;
  delegatePeerId?: string | null;
  approveDelegation?: boolean;
};

function compactRetrievalFilters(
  filters: RetrievalFilters | undefined,
): RetrievalFilters | undefined {
  if (!filters) {
    return undefined;
  }
  const cleaned: RetrievalFilters = {};
  if (filters.source_type) cleaned.source_type = filters.source_type;
  if (filters.source_name?.trim()) cleaned.source_name = filters.source_name.trim();
  if (filters.file_ext?.trim()) cleaned.file_ext = filters.file_ext.trim();
  if (filters.section_heading?.trim()) {
    cleaned.section_heading = filters.section_heading.trim();
  }
  return Object.keys(cleaned).length > 0 ? cleaned : undefined;
}

const RETRY_MAX = Number(import.meta.env.CHAT_STREAM_RETRY_MAX_ATTEMPTS ?? "5");
const RETRY_BASE_MS = Number(import.meta.env.CHAT_STREAM_RETRY_BASE_MS ?? "500");
const mockMode = import.meta.env.VITE_MOCK_API === "true";

function normalizeCitations(value: MessageRecord["citations"]): Citation[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter(
    (item): item is Citation =>
      typeof item === "object" && item !== null && "chunk_id" in item,
  );
}

function normalizeThinkingSteps(value: unknown): ThinkingStep[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value.filter(
    (item): item is ThinkingStep =>
      typeof item === "object" &&
      item !== null &&
      "step_id" in item &&
      "label" in item &&
      "status" in item &&
      "detail" in item,
  );
}

export function useChatStream() {
  const queryClient = useQueryClient();
  const { connect, cancel } = useSSE();
  const operationRef = useRef(0);
  const operationControllerRef = useRef<AbortController | null>(null);
  const operationSessionIdRef = useRef<string | null>(null);
  const setStatus = useChatStore((state) => state.setStatus);
  const upsertThinkingStep = useChatStore((state) => state.upsertThinkingStep);
  const appendTimelineEvent = useChatStore((state) => state.appendTimelineEvent);
  const appendDraft = useChatStore((state) => state.appendDraft);
  const resetDraft = useChatStore((state) => state.resetDraft);
  const setCitations = useChatStore((state) => state.setCitations);
  const markDone = useChatStore((state) => state.markDone);
  const markError = useChatStore((state) => state.markError);
  const incrementRetry = useChatStore((state) => state.incrementRetry);
  const resetSessionStream = useChatStore((state) => state.resetSessionStream);

  const applyDone = useCallback(
    async (payload: StreamDonePayload, _cursor: string) => {
      const key = ["messages", payload.session_id];
      queryClient.setQueryData<MessageRecord[]>(key, (prev = []) => {
        const filtered = prev.filter((item) => item.id !== payload.message_id);
        return [
          ...filtered,
          {
            id: payload.message_id,
            session_id: payload.session_id,
            user_id: "",
            role: "assistant",
            content: payload.content,
            bin_ids_used: payload.bin_ids_used,
            retrieval_mode: payload.retrieval_mode,
            citations: payload.citations,
            provider_metadata: payload.provider_metadata,
            prompt_versions: payload.prompt_versions,
          },
        ];
      });
      await queryClient.invalidateQueries({ queryKey: key });
    },
    [queryClient],
  );

  const sendMessage = useCallback(
    async ({
      sessionId,
      message,
      binIds,
      retrievalFilters,
      verificationMode,
      cursor,
      delegatePeerId,
      approveDelegation,
    }: SendMessageArgs) => {
      const normalizedFilters = compactRetrievalFilters(retrievalFilters);
      operationControllerRef.current?.abort();
      const controller = new AbortController();
      operationControllerRef.current = controller;
      operationSessionIdRef.current = sessionId;
      const operation = ++operationRef.current;
      const isCurrent = () =>
        operationRef.current === operation && !controller.signal.aborted;

      if (mockMode) {
        const key = ["messages", sessionId];
        queryClient.setQueryData<MessageRecord[]>(key, (prev = []) => [
          ...prev,
          {
            id: `mock-user-${Date.now()}`,
            session_id: sessionId,
            user_id: "00000000-0000-0000-0000-000000000001",
            role: "user",
            content: message,
            bin_ids_used: binIds,
            retrieval_mode: null,
            citations: [],
            provider_metadata: {},
            prompt_versions: {},
          },
        ]);

        setStatus("streaming");
        const mockThinking: ThinkingStep[] = [
          {
            step_id: "retrieval_decision:1",
            node_name: "retrieval_decision",
            label: "Selecting retrieval mode",
            status: "completed",
            detail: "Selected grounded retrieval.",
            attempt: 1,
          },
          {
            step_id: "answer_generator:1",
            node_name: "answer_generator",
            label: "Drafting answer",
            status: "completed",
            detail: "Drafted a grounded answer.",
            attempt: 1,
          },
        ];
        for (const step of mockThinking) {
          upsertThinkingStep(step, `mock:${Date.now()}`);
        }
        const chunks = ["Sure, ", "here is ", "a mock ", "streamed ", "answer."];
        for (const chunk of chunks) {
          await new Promise((resolve) => setTimeout(resolve, 60));
          if (!isCurrent()) return;
          appendDraft(chunk, `mock:${Date.now()}`);
        }
        const payload: StreamDonePayload = {
          message_id: `mock-assistant-${Date.now()}`,
          session_id: sessionId,
          content: "Sure, here is a mock streamed answer.",
          retrieval_mode: binIds.length ? "grounded" : "parametric",
          citations: binIds.length
            ? [
                {
                  item_name: "mock_source.txt",
                  chunk_excerpt: "Mock citation excerpt for screenshot mode.",
                  bin_title: "Policy Bin",
                  chunk_id: "mock_chunk_1",
                  score: 0.9,
                },
              ]
            : [],
          bin_ids_used: binIds,
          provider_metadata: { mocked: true, thinking_steps: mockThinking },
          prompt_versions: { answer_generator: "v1" },
        };
        await applyDone(payload, `mock:${Date.now()}`);
        markDone(payload, `mock:${Date.now()}`);
        return;
      }

      const key = ["messages", sessionId];
      let optimisticId: string | null = null;
      if (!cursor) {
        resetSessionStream(sessionId);
        optimisticId = `optimistic-user-${Date.now()}`;
        queryClient.setQueryData<MessageRecord[]>(key, (prev = []) => [
          ...prev,
          {
            id: optimisticId!,
            session_id: sessionId,
            user_id: "",
            role: "user",
            content: message,
            bin_ids_used: binIds,
            retrieval_mode: null,
            citations: [],
            provider_metadata: {},
            prompt_versions: {},
          },
        ]);
      }
      setStatus(cursor ? "reconnecting" : "connecting", sessionId);

      const attemptConnect = async (
        attempt: number,
        activeCursor: string | null,
      ): Promise<void> => {
        if (!isCurrent()) return;
        let streamError: StreamErrorPayload | null = null;

        try {
          await connect(
            `/api/v1/chat/sessions/${sessionId}/message`,
            {
              message: activeCursor ? undefined : message,
              bin_ids: activeCursor ? undefined : binIds,
              retrieval_filters: activeCursor ? undefined : normalizedFilters,
              verification_mode: activeCursor ? undefined : (verificationMode ?? undefined),
              cursor: activeCursor ?? undefined,
              delegate_peer_id: activeCursor ? undefined : (delegatePeerId ?? undefined),
              approve_delegation: activeCursor ? undefined : (approveDelegation || undefined),
            },
            {
              onThinking: (payload, eventCursor) => {
                if (!isCurrent()) return;
                upsertThinkingStep(payload, eventCursor, sessionId);
              },
              onToken: (payload, eventCursor) => {
                if (!isCurrent()) return;
                appendDraft(payload.text, eventCursor, sessionId);
              },
              onDraftReset: (_payload, eventCursor) => {
                if (!isCurrent()) return;
                resetDraft(eventCursor, sessionId);
              },
              onCitations: (payload, eventCursor) => {
                if (!isCurrent()) return;
                setCitations(payload.citations, eventCursor, sessionId);
              },
              onToolCall: (payload, eventCursor) => {
                if (!isCurrent()) return;
                appendTimelineEvent({ kind: "tool_call", ...payload }, eventCursor, sessionId);
              },
              onToolResult: (payload, eventCursor) => {
                if (!isCurrent()) return;
                appendTimelineEvent({ kind: "tool_result", ...payload }, eventCursor, sessionId);
              },
              onAgentHandoff: (payload, eventCursor) => {
                if (!isCurrent()) return;
                appendTimelineEvent({ kind: "agent_handoff", ...payload }, eventCursor, sessionId);
              },
              onDone: async (payload, eventCursor) => {
                if (!isCurrent()) return;
                await applyDone(payload, eventCursor);
                if (!isCurrent()) return;
                markDone(payload, eventCursor, sessionId);
                await queryClient.invalidateQueries({ queryKey: ["sessions"] });
                await queryClient.invalidateQueries({
                  queryKey: ["session", sessionId],
                });
              },
              onHeartbeat: () => {
                if (!isCurrent()) return;
                setStatus("streaming", sessionId);
              },
              onError: (payload) => {
                if (!isCurrent()) return;
                streamError = payload;
                markError(payload, sessionId);
                if (payload.code === "access_changed") {
                  queryClient.setQueryData(["messages", sessionId], []);
                  void queryClient.invalidateQueries({
                    queryKey: ["messages", sessionId],
                  });
                  void queryClient.invalidateQueries({ queryKey: ["bins"] });
                  void queryClient.invalidateQueries({
                    queryKey: ["workspaces"],
                  });
                }
              },
              onUnknown: () => {
                // Non-fatal diagnostics only.
              },
            },
            { cursor: activeCursor, signal: controller.signal },
          );
        } catch (error) {
          if (
            !isCurrent() ||
            (error instanceof DOMException && error.name === "AbortError")
          ) {
            return;
          }
          streamError = toStreamError(error);
          markError(streamError, sessionId);
        }

        if (!isCurrent() || !streamError) {
          return;
        }
        if (
          ["cursor_invalid", "access_changed", "not_found", "forbidden"].includes(
            streamError.code,
          )
        ) {
          return;
        }
        if (attempt >= RETRY_MAX) {
          return;
        }

        const sessionState = useChatStore.getState().sessionStreams[sessionId];
        const resumeCursor = sessionState?.cursor ?? useChatStore.getState().cursor;
        if (!resumeCursor) {
          if (optimisticId) {
            queryClient.setQueryData<MessageRecord[]>(key, (prev = []) =>
              prev.filter((item) => item.id !== optimisticId),
            );
          }
          return;
        }

        incrementRetry(sessionId);
        await new Promise<void>((resolve) => {
          const finish = () => {
            clearTimeout(timer);
            controller.signal.removeEventListener("abort", finish);
            resolve();
          };
          const timer = setTimeout(finish, RETRY_BASE_MS * (attempt + 1));
          controller.signal.addEventListener("abort", finish, { once: true });
          if (controller.signal.aborted) finish();
        });
        await attemptConnect(attempt + 1, resumeCursor);
      };

      await attemptConnect(0, cursor ?? null);
    },
    [
      appendDraft,
      appendTimelineEvent,
      applyDone,
      connect,
      incrementRetry,
      markDone,
      markError,
      queryClient,
      resetDraft,
      resetSessionStream,
      setCitations,
      setStatus,
      upsertThinkingStep,
    ],
  );

  const retryFromCursor = useCallback(
    async (sessionId: string) => {
      const store = useChatStore.getState();
      const cursor = store.sessionStreams[sessionId]?.cursor ?? store.cursor;
      if (!cursor) {
        return;
      }
      await sendMessage({
        sessionId,
        message: "",
        binIds: [],
        cursor,
      });
    },
    [sendMessage],
  );

  const cancelStream = useCallback(() => {
    operationRef.current += 1;
    operationControllerRef.current?.abort();
    const targetSessionId = operationSessionIdRef.current;
    operationSessionIdRef.current = null;
    cancel();
    const activeId = useChatStore.getState().activeSessionId;
    if (targetSessionId && targetSessionId !== activeId) {
      resetSessionStream(targetSessionId);
    }
    resetSessionStream(activeId);
    setStatus("offline", activeId);
  }, [cancel, resetSessionStream, setStatus]);

  return {
    sendMessage,
    retryFromCursor,
    cancelStream,
  };
}

function normalizePersistedTimelineEvents(
  providerMetadata: Record<string, unknown> | null | undefined,
  thinkingSteps: ThinkingStep[],
): ExecutionEvent[] {
  const rawEvents = (
    providerMetadata as { stream?: { events?: unknown } } | null | undefined
  )?.stream?.events;
  if (!Array.isArray(rawEvents)) {
    return thinkingSteps.map((step) => ({ kind: "thinking", step }));
  }

  const timeline: ExecutionEvent[] = [];
  for (const item of rawEvents) {
    if (typeof item !== "object" || item === null) continue;
    const record = item as { event?: unknown; data?: unknown; ts?: unknown };
    const eventName = record.event;
    const data =
      typeof record.data === "object" && record.data !== null
        ? (record.data as Record<string, unknown>)
        : null;
    if (!data) continue;

    if (
      eventName === "thinking" &&
      typeof data.step_id === "string" &&
      typeof data.label === "string" &&
      typeof data.status === "string" &&
      typeof data.detail === "string"
    ) {
      const step: ThinkingStep = {
        step_id: data.step_id,
        node_name: String(data.node_name ?? ""),
        label: data.label,
        status: data.status as ThinkingStep["status"],
        detail: data.detail,
        attempt: Number(data.attempt ?? 1),
        provider: typeof data.provider === "string" ? data.provider : null,
        model: typeof data.model === "string" ? data.model : null,
        ts: typeof record.ts === "string" ? record.ts : undefined,
      };
      const existingIdx = timeline.findIndex(
        (ev) => ev.kind === "thinking" && ev.step.step_id === step.step_id,
      );
      if (existingIdx >= 0) {
        timeline[existingIdx] = { kind: "thinking", step };
      } else {
        timeline.push({ kind: "thinking", step });
      }
    } else if (
      eventName === "tool_call" &&
      typeof data.id === "string" &&
      typeof data.name === "string"
    ) {
      timeline.push({
        kind: "tool_call",
        id: data.id,
        name: data.name,
        arguments:
          typeof data.arguments === "string" ||
          (typeof data.arguments === "object" && data.arguments !== null)
            ? (data.arguments as Record<string, unknown> | string)
            : undefined,
        ts: typeof record.ts === "string" ? record.ts : undefined,
      });
    } else if (
      eventName === "tool_result" &&
      typeof data.id === "string" &&
      typeof data.name === "string"
    ) {
      timeline.push({
        kind: "tool_result",
        id: data.id,
        name: data.name,
        status: data.status === "error" ? "error" : "ok",
        summary: String(data.summary ?? ""),
        ts: typeof record.ts === "string" ? record.ts : undefined,
      });
    } else if (
      eventName === "agent_handoff" &&
      typeof data.id === "string" &&
      typeof data.agent_name === "string"
    ) {
      timeline.push({
        kind: "agent_handoff",
        id: data.id,
        agent_name: data.agent_name,
        status: String(data.status ?? "running"),
        detail: String(data.detail ?? ""),
        ts: typeof record.ts === "string" ? record.ts : undefined,
      });
    }
  }

  return timeline.length > 0
    ? timeline
    : thinkingSteps.map((step) => ({ kind: "thinking", step }));
}

export function useMessageViewModel(messages: MessageRecord[] | undefined) {
  return useMemo(() => {
    return (messages ?? []).map((message) => {
      const thinkingSteps = normalizeThinkingSteps(
        (message.provider_metadata as { thinking_steps?: unknown } | null)
          ?.thinking_steps,
      );
      const timelineEvents = normalizePersistedTimelineEvents(
        message.provider_metadata,
        thinkingSteps,
      );
      return {
        ...message,
        citationsNormalized: normalizeCitations(message.citations),
        thinkingSteps,
        timelineEvents,
      };
    });
  }, [messages]);
}

export function toStreamError(error: unknown): StreamErrorPayload {
  if (error instanceof ApiError) {
    return {
      code: error.code,
      message: error.message,
      details: error.details,
    };
  }
  if (error instanceof Error) {
    return { code: "client_error", message: error.message };
  }
  return { code: "client_error", message: "Unknown client error" };
}
