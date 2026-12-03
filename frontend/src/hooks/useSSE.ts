import { useCallback, useEffect, useRef } from "react";

import { decodeStreamEnvelope, isKnownStreamEvent, openSSE } from "@/lib/stream/sse";
import type {
  AgentHandoffEventPayload,
  Citation,
  StreamDonePayload,
  StreamEnvelope,
  StreamErrorPayload,
  StreamEventName,
  StreamThinkingPayload,
  ToolCallEventPayload,
  ToolResultEventPayload,
} from "@/types/chat";

type SSEHandlerMap = {
  onThinking?: (payload: StreamThinkingPayload, cursor: string) => void;
  onToken?: (payload: { text: string }, cursor: string) => void;
  onDraftReset?: (payload: { attempt?: number; reason?: string }, cursor: string) => void;
  onCitations?: (payload: { citations: Citation[]; retrieval_mode: string }, cursor: string) => void;
  onToolCall?: (payload: ToolCallEventPayload, cursor: string) => void;
  onToolResult?: (payload: ToolResultEventPayload, cursor: string) => void;
  onAgentHandoff?: (payload: AgentHandoffEventPayload, cursor: string) => void;
  onDone?: (payload: StreamDonePayload, cursor: string) => void | Promise<void>;
  onHeartbeat?: (payload: { status: string }, cursor: string) => void;
  onError?: (payload: StreamErrorPayload, cursor: string) => void;
  onUnknown?: (event: { event: string; raw: string }) => void;
};

function parseEnvelope<T>(raw: string): StreamEnvelope<T> {
  return JSON.parse(raw) as StreamEnvelope<T>;
}

export function useSSE() {
  const controllerRef = useRef<AbortController | null>(null);

  const cancel = useCallback(() => {
    controllerRef.current?.abort();
    controllerRef.current = null;
  }, []);

  useEffect(() => cancel, [cancel]);

  const connect = useCallback(
    async (
      path: string,
      payload: unknown,
      handlers: SSEHandlerMap,
      options?: { cursor?: string | null; signal?: AbortSignal },
    ) => {
      cancel();
      const controller = new AbortController();
      controllerRef.current = controller;

      const upstreamSignal = options?.signal;
      const onAbort = () => controller.abort();
      if (upstreamSignal) {
        if (upstreamSignal.aborted) controller.abort();
        upstreamSignal.addEventListener("abort", onAbort, { once: true });
      }

      try {
        await openSSE(
          path,
          payload,
          {
            onEvent: async (event) => {
              if (!isKnownStreamEvent(event.event)) {
                handlers.onUnknown?.({ event: event.event, raw: event.data });
                return;
              }

              const knownEvent = event.event as StreamEventName;
              if (knownEvent === "thinking") {
                const envelope = decodeStreamEnvelope<StreamThinkingPayload>(event);
                handlers.onThinking?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "token") {
                const envelope = parseEnvelope<{ text: string }>(event.data);
                handlers.onToken?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "draft_reset") {
                const envelope = decodeStreamEnvelope<{ attempt?: number; reason?: string }>(event);
                handlers.onDraftReset?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "citations") {
                const envelope = decodeStreamEnvelope<{ citations: Citation[]; retrieval_mode: string }>(event);
                handlers.onCitations?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "tool_call") {
                const envelope = decodeStreamEnvelope<ToolCallEventPayload>(event);
                handlers.onToolCall?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "tool_result") {
                const envelope = decodeStreamEnvelope<ToolResultEventPayload>(event);
                handlers.onToolResult?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "agent_handoff") {
                const envelope = decodeStreamEnvelope<AgentHandoffEventPayload>(event);
                handlers.onAgentHandoff?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "done") {
                const envelope = decodeStreamEnvelope<StreamDonePayload>(event);
                await handlers.onDone?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "heartbeat") {
                const envelope = decodeStreamEnvelope<{ status: string }>(event);
                handlers.onHeartbeat?.(envelope.data, envelope.id);
                return;
              }
              if (knownEvent === "error") {
                const envelope = decodeStreamEnvelope<StreamErrorPayload>(event);
                handlers.onError?.(envelope.data, envelope.id);
              }
            },
            onUnknownEvent: (event) => {
              handlers.onUnknown?.({ event: event.event, raw: event.data });
            },
          },
          controller.signal,
          options?.cursor ? { "Last-Event-ID": options.cursor } : undefined,
        );
      } finally {
        upstreamSignal?.removeEventListener("abort", onAbort);
        if (controllerRef.current === controller) controllerRef.current = null;
      }
    },
    [cancel],
  );

  return {
    connect,
    cancel,
  };
}
