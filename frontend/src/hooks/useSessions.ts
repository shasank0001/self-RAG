import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";

import { apiFetch } from "@/lib/api/client";
import { mockMessagesBySession, mockSessions } from "@/lib/mocks/chatFixtures";
import { useChatStore } from "@/store/chatStore";
import type { MessageRecord, SessionListItem, SessionRecord } from "@/types/chat";

export type UpdateSessionBinsArgs = {
  sessionId: string;
  binIds: string[];
};

const mockMode = import.meta.env.VITE_MOCK_API === "true";

function toSessionListItem(session: SessionRecord): SessionListItem {
  return {
    id: session.id,
    title: session.title,
    lastMessageAt: session.updated_at ?? session.created_at ?? null,
  };
}

export function useSessions() {
  return useQuery({
    queryKey: ["sessions"],
    queryFn: mockMode
      ? async () => mockSessions
      : () => apiFetch<SessionRecord[]>("/api/v1/sessions"),
  });
}

export function useSession(sessionId: string | undefined) {
  return useQuery({
    queryKey: ["session", sessionId],
    enabled: Boolean(sessionId),
    queryFn: mockMode
      ? async () =>
          mockSessions.find((session) => session.id === sessionId) as SessionRecord
      : () => apiFetch<SessionRecord>(`/api/v1/sessions/${sessionId}`),
  });
}

export function useSessionMessages(sessionId: string | undefined) {
  return useQuery({
    queryKey: ["messages", sessionId],
    enabled: Boolean(sessionId),
    queryFn: mockMode
      ? async () => (sessionId ? (mockMessagesBySession[sessionId] ?? []) : [])
      : () => apiFetch<MessageRecord[]>(`/api/v1/sessions/${sessionId}/messages`),
  });
}

export function useCreateSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (payload: {
      title: string;
      initial_bin_ids: string[];
      last_active_bin_ids: string[];
    }) => {
      if (mockMode) {
        const now = new Date().toISOString();
        return {
          id: `mock-${Date.now()}`,
          user_id: "00000000-0000-0000-0000-000000000001",
          title: payload.title,
          initial_bin_ids: payload.initial_bin_ids,
          last_active_bin_ids: payload.last_active_bin_ids,
          created_at: now,
          updated_at: now,
        } satisfies SessionRecord;
      }
      return apiFetch<SessionRecord>("/api/v1/sessions", {
        method: "POST",
        body: payload,
      });
    },
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

export function useDeleteSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (sessionId: string) => {
      if (mockMode) return undefined;
      return apiFetch<void>(`/api/v1/sessions/${sessionId}`, { method: "DELETE" });
    },
    onSuccess: async (_data, sessionId) => {
      if (useChatStore.getState().activeSessionId === sessionId) {
        useChatStore.getState().setActiveSession(null);
      }
      queryClient.removeQueries({ queryKey: ["messages", sessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

export function useUpdateSessionBins() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async ({ sessionId, binIds }: UpdateSessionBinsArgs) => {
      if (mockMode) {
        const match = mockSessions.find((item) => item.id === sessionId);
        return {
          ...(match ?? mockSessions[0]),
          id: sessionId,
          last_active_bin_ids: binIds,
        } satisfies SessionRecord;
      }
      return apiFetch<SessionRecord>(`/api/v1/sessions/${sessionId}/bins`, {
        method: "PATCH",
        body: { bin_ids: binIds },
      });
    },
    onSuccess: async (_data, vars) => {
      await queryClient.invalidateQueries({ queryKey: ["session", vars.sessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

export function useHistoryList() {
  const sessionsQuery = useSessions();
  const sessions = sessionsQuery.data ?? [];

  const items = useMemo(() => sessions.map(toSessionListItem), [sessions]);

  return {
    isLoading: sessionsQuery.isLoading,
    error: sessionsQuery.error ?? null,
    items,
  };
}
