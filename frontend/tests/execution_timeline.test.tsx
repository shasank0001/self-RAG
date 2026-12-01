import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, expect, test, vi } from "vitest";

import { ThinkingPanel } from "@/components/ThinkingPanel";
import { useChatStream } from "@/hooks/useChatStream";
import { isKnownStreamEvent } from "@/lib/stream/sse";
import { useChatStore } from "@/store/chatStore";

vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useChatStore.getState().resetStreamState();
  useChatStore.getState().setActiveSession(null);
});

test("chatStore isolates stream state per sessionId and projects active session", () => {
  const store = useChatStore.getState();
  store.setActiveSession("session-a");
  store.appendDraft("Answer A", "m-a:1", "session-a");
  store.appendTimelineEvent(
    { kind: "tool_call", id: "tc-1", name: "search_bins", arguments: { query: "pgvector" } },
    "m-a:2",
    "session-a",
  );

  // Background update to session-b does not pollute session-a's active draft.
  store.appendDraft("Answer B", "m-b:1", "session-b");
  expect(useChatStore.getState().draftAssistantText).toBe("Answer A");
  expect(useChatStore.getState().timelineEvents).toHaveLength(1);

  // Switching to session-b projects session-b's state cleanly.
  store.setActiveSession("session-b");
  expect(useChatStore.getState().draftAssistantText).toBe("Answer B");
  expect(useChatStore.getState().timelineEvents).toHaveLength(0);

  // Switching back restores session-a.
  store.setActiveSession("session-a");
  expect(useChatStore.getState().draftAssistantText).toBe("Answer A");
  expect(useChatStore.getState().timelineEvents).toHaveLength(1);
});

test("ThinkingPanel renders thinking, tool calls, tool results, and agent handoffs", () => {
  render(
    <ThinkingPanel
      steps={[]}
      isStreaming
      events={[
        {
          kind: "thinking",
          step: {
            step_id: "retrieval:1",
            node_name: "retrieval",
            label: "Searching selected bins",
            status: "completed",
            detail: "Found 3 matching chunks.",
            attempt: 1,
          },
        },
        {
          kind: "tool_call",
          id: "t1",
          name: "search_bins",
          arguments: { query: "failover" },
        },
        {
          kind: "tool_result",
          id: "t1",
          name: "search_bins",
          status: "ok",
          summary: "Returned 2 passages from oncall_failover.md",
        },
        {
          kind: "agent_handoff",
          id: "a1",
          agent_name: "Docs Research Peer",
          status: "Completed",
          detail: "Verified latest pgvector HNSW release notes.",
        },
      ]}
    />,
  );

  expect(screen.getByText("Searching selected bins")).toBeTruthy();
  expect(screen.getByText("Tool call: search_bins")).toBeTruthy();
  expect(screen.getByText("Tool result: search_bins")).toBeTruthy();
  expect(screen.getByText("Agent handoff: Docs Research Peer")).toBeTruthy();

  const toggle = screen.getByRole("button", { name: /Activity/ });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
});

test("isKnownStreamEvent recognizes extensible agent and tool events", () => {
  expect(isKnownStreamEvent("tool_call")).toBe(true);
  expect(isKnownStreamEvent("tool_result")).toBe(true);
  expect(isKnownStreamEvent("agent_handoff")).toBe(true);
  expect(isKnownStreamEvent("token")).toBe(true);
  expect(isKnownStreamEvent("unknown_custom_event")).toBe(false);
});

test("useChatStream sends retrieval_filters when set and omits them when empty", async () => {
  const donePayload = {
    message_id: "11111111-1111-1111-1111-111111111111",
    session_id: "session-filter",
    content: "ok",
    bin_ids_used: [],
    retrieval_mode: "grounded",
    citations: [],
    provider_metadata: {},
    prompt_versions: {},
  };
  const makeStream = () =>
    new ReadableStream<Uint8Array>({
      start(controller) {
        const frame = `event: done\nid: m:1\ndata: ${JSON.stringify({ id: "m:1", event: "done", data: donePayload })}\n\n`;
        controller.enqueue(new TextEncoder().encode(frame));
        controller.close();
      },
    });
  const fetchMock = vi.fn(async () => new Response(makeStream()));
  vi.stubGlobal("fetch", fetchMock);

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useChatStream(), { wrapper });

  await act(async () => {
    await result.current.sendMessage({
      sessionId: "session-filter",
      message: "Check failover steps",
      binIds: ["bin-1"],
      retrievalFilters: { source_type: "notion", file_ext: "md", source_name: "  runbook.md  " },
    });
  });

  const firstBody = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body));
  expect(firstBody.retrieval_filters).toEqual({
    source_type: "notion",
    file_ext: "md",
    source_name: "runbook.md",
  });

  await act(async () => {
    await result.current.sendMessage({
      sessionId: "session-filter",
      message: "Unfiltered question",
      binIds: ["bin-1"],
      retrievalFilters: { source_name: "   " },
    });
  });

  const secondBody = JSON.parse(String(fetchMock.mock.calls[1]?.[1]?.body));
  expect(secondBody.retrieval_filters).toBeUndefined();
});
