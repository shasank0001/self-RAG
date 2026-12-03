import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import type {
  Citation,
  ExecutionEvent,
  StreamDonePayload,
  StreamErrorPayload,
  ThinkingStep,
} from "@/types/chat";

export type ConnectionStatus = "idle" | "connecting" | "streaming" | "reconnecting" | "offline" | "error";

export type SessionStreamState = {
  status: ConnectionStatus;
  draftAssistantText: string;
  cursor: string | null;
  citations: Citation[];
  thinkingSteps: ThinkingStep[];
  timelineEvents: ExecutionEvent[];
  retryCount: number;
  lastError: StreamErrorPayload | null;
};

const DEFAULT_BUCKET_KEY = "__default__";

function emptySessionStream(): SessionStreamState {
  return {
    status: "idle",
    draftAssistantText: "",
    cursor: null,
    citations: [],
    thinkingSteps: [],
    timelineEvents: [],
    retryCount: 0,
    lastError: null,
  };
}

function resolveBucketKey(activeSessionId: string | null, explicitSessionId?: string | null): string {
  return explicitSessionId ?? activeSessionId ?? DEFAULT_BUCKET_KEY;
}

type ChatStore = SessionStreamState & {
  activeSessionId: string | null;
  sessionStreams: Record<string, SessionStreamState>;
  setStatus: (status: ConnectionStatus, sessionId?: string | null) => void;
  setActiveSession: (sessionId: string | null) => void;
  upsertThinkingStep: (step: ThinkingStep, cursor: string | null, sessionId?: string | null) => void;
  appendTimelineEvent: (event: ExecutionEvent, cursor: string | null, sessionId?: string | null) => void;
  appendDraft: (chunk: string, cursor: string | null, sessionId?: string | null) => void;
  resetDraft: (cursor: string | null, sessionId?: string | null) => void;
  setCitations: (citations: Citation[], cursor: string | null, sessionId?: string | null) => void;
  markDone: (payload: StreamDonePayload, cursor: string | null, sessionId?: string | null) => void;
  markError: (payload: StreamErrorPayload, sessionId?: string | null) => void;
  incrementRetry: (sessionId?: string | null) => void;
  resetSessionStream: (sessionId?: string | null) => void;
  resetStreamState: () => void;
};

function updateBucket(
  state: ChatStore,
  explicitSessionId: string | null | undefined,
  updater: (current: SessionStreamState) => SessionStreamState,
): Partial<ChatStore> {
  const key = resolveBucketKey(state.activeSessionId, explicitSessionId);
  const current = state.sessionStreams[key] ?? emptySessionStream();
  const nextBucket = updater(current);
  const sessionStreams = { ...state.sessionStreams, [key]: nextBucket };
  const activeKey = resolveBucketKey(state.activeSessionId, undefined);
  if (key === activeKey || state.activeSessionId === null || explicitSessionId === undefined) {
    return { ...nextBucket, sessionStreams };
  }
  return { sessionStreams };
}

export const useChatStore = create<ChatStore>()(
  persist(
    (set) => ({
      ...emptySessionStream(),
      activeSessionId: null,
      sessionStreams: {},
      setStatus: (status, sessionId) =>
        set((state) => updateBucket(state, sessionId, (cur) => ({ ...cur, status }))),
      setActiveSession: (sessionId) =>
        set((state) => {
          const nextKey = sessionId ?? DEFAULT_BUCKET_KEY;
          const projected = state.sessionStreams[nextKey] ?? emptySessionStream();
          return {
            activeSessionId: sessionId,
            ...projected,
          };
        }),
      upsertThinkingStep: (step, cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => {
            const stepIndex = cur.thinkingSteps.findIndex((item) => item.step_id === step.step_id);
            const thinkingSteps =
              stepIndex >= 0
                ? cur.thinkingSteps.map((item, idx) => (idx === stepIndex ? { ...item, ...step } : item))
                : [...cur.thinkingSteps, step];

            const eventIndex = cur.timelineEvents.findIndex(
              (item) => item.kind === "thinking" && item.step.step_id === step.step_id,
            );
            const timelineEvents: ExecutionEvent[] =
              eventIndex >= 0
                ? cur.timelineEvents.map((item, idx) =>
                    idx === eventIndex && item.kind === "thinking"
                      ? { kind: "thinking", step: { ...item.step, ...step } }
                      : item,
                  )
                : [...cur.timelineEvents, { kind: "thinking", step }];

            return {
              ...cur,
              thinkingSteps,
              timelineEvents,
              cursor: cursor ?? cur.cursor,
              status: "streaming",
              lastError: null,
            };
          }),
        ),
      appendTimelineEvent: (event, cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            timelineEvents: [...cur.timelineEvents, event],
            cursor: cursor ?? cur.cursor,
            status: "streaming",
            lastError: null,
          })),
        ),
      appendDraft: (chunk, cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            draftAssistantText: `${cur.draftAssistantText}${chunk}`,
            cursor: cursor ?? cur.cursor,
            status: "streaming",
            lastError: null,
          })),
        ),
      resetDraft: (cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            draftAssistantText: "",
            cursor: cursor ?? cur.cursor,
            status: "streaming",
            lastError: null,
          })),
        ),
      setCitations: (citations, cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            citations,
            cursor: cursor ?? cur.cursor,
            lastError: null,
          })),
        ),
      markDone: (payload, _cursor, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId ?? payload.session_id, () => emptySessionStream()),
        ),
      markError: (payload, sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            status: "error",
            lastError: payload,
            cursor: ["cursor_invalid", "access_changed"].includes(payload.code) ? null : cur.cursor,
            ...(payload.code === "access_changed"
              ? { draftAssistantText: "", citations: [], thinkingSteps: [], timelineEvents: [] }
              : {}),
          })),
        ),
      incrementRetry: (sessionId) =>
        set((state) =>
          updateBucket(state, sessionId, (cur) => ({
            ...cur,
            retryCount: cur.retryCount + 1,
            status: "reconnecting",
          })),
        ),
      resetSessionStream: (sessionId) =>
        set((state) => updateBucket(state, sessionId, () => emptySessionStream())),
      resetStreamState: () =>
        set((state) => ({
          ...emptySessionStream(),
          sessionStreams: {},
          activeSessionId: state.activeSessionId,
        })),
    }),
    {
      name: "self-rag-chat-store",
      storage: createJSONStorage(() => localStorage),
      partialize: (state) => ({
        activeSessionId: state.activeSessionId,
      }),
    },
  ),
);
