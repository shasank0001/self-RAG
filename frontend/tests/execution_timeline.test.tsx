import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";

import { ThinkingPanel } from "@/components/ThinkingPanel";
import { isKnownStreamEvent } from "@/lib/stream/sse";
import { useChatStore } from "@/store/chatStore";

afterEach(() => {
  cleanup();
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
