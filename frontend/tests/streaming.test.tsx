import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ChatPage } from "@/pages/ChatPage";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { useChatStream } from "@/hooks/useChat";
import { apiFetch } from "@/lib/api/client";
import { parseSSEStream } from "@/lib/stream/sse";
import { useChatStore } from "@/store/chatStore";

vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

const id = "11111111-1111-1111-1111-111111111111";
const args = { sessionId: "session", message: "hello", binIds: [] };
const thinking = { step_id: "answer:1", node_name: "answer_generator", label: "Drafting answer", status: "started", detail: "", attempt: 1 };
const done = { message_id: id, session_id: "session", content: "hello", bin_ids_used: [], retrieval_mode: "parametric", citations: [], provider_metadata: {}, prompt_versions: {} };
const frame = (event: string, sequence: number, data: unknown) => `event: ${event}\nid: ${id}:${sequence}\ndata: ${JSON.stringify({ id: `${id}:${sequence}`, event, data })}\n\n`;
const bytes = (text: string) => new TextEncoder().encode(text);
const streamOf = (text: string) => new ReadableStream<Uint8Array>({ start(c) { c.enqueue(bytes(text)); c.close(); } });

function setupHook() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  return { ...renderHook(() => useChatStream(), { wrapper }), client };
}

beforeEach(() => {
  useChatStore.getState().resetStreamState();
  Object.defineProperty(HTMLElement.prototype, "scrollTo", { configurable: true, value: vi.fn() });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

test("successful empty DELETE resolves and allows mutation success", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
  await expect(apiFetch("/session", { method: "DELETE" })).resolves.toBeUndefined();
});

test("EOF before done/error rejects, including a partially received frame", async () => {
  await expect(parseSSEStream(streamOf(frame("token", 1, { text: "partial" })), { onEvent() {} })).rejects.toThrow("terminal event");
  await expect(parseSSEStream(streamOf("event: token\ndata: {"), { onEvent() {} })).rejects.toThrow("terminal event");
});

test("CRLF and UTF-8 split across byte chunks preserve text and await terminal handlers", async () => {
  const payload = bytes((frame("token", 1, { text: "café" }) + frame("done", 2, done)).replaceAll("\n", "\r\n"));
  const stream = new ReadableStream<Uint8Array>({ start(c) { for (const value of payload) c.enqueue(new Uint8Array([value])); c.close(); } });
  let text = "";
  let completed = false;
  await parseSSEStream(stream, { async onEvent(event) {
    if (event.event === "token") text += JSON.parse(event.data).data.text;
    if (event.event === "done") { await Promise.resolve(); completed = true; }
  } });
  expect(text).toBe("café");
  expect(completed).toBe(true);
});

test("the chat hook resumes a prematurely closed stream from its last cursor", async () => {
  const fetchMock = vi.fn()
    .mockResolvedValueOnce(new Response(streamOf(frame("thinking", 1, thinking))))
    .mockResolvedValueOnce(new Response(streamOf(frame("token", 2, { text: "hello" }) + frame("done", 3, done))));
  vi.stubGlobal("fetch", fetchMock);
  const { result, client } = setupHook();
  await act(async () => { await result.current.sendMessage(args); });
  expect(fetchMock).toHaveBeenCalledTimes(2);
  const request = fetchMock.mock.calls[1][1];
  expect(request.headers["Last-Event-ID"]).toBe(`${id}:1`);
  expect(JSON.parse(request.body)).toEqual({ cursor: `${id}:1` });
  expect(useChatStore.getState().status).toBe("idle");
  expect(client.getQueryData(["messages", "session"])).toEqual(expect.arrayContaining([expect.objectContaining({ id, content: "hello" })]));
});

test("cancel during a read does not reconnect or overwrite the offline state", async () => {
  let started!: () => void;
  const ready = new Promise<void>(resolve => { started = resolve; });
  const fetchMock = vi.fn(async () => new Response(new ReadableStream({ start(c) { c.enqueue(bytes(frame("thinking", 1, thinking))); started(); } })));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = setupHook();
  let sending!: Promise<void>;
  await act(async () => { sending = result.current.sendMessage(args); await ready; });
  await act(async () => { result.current.cancelStream(); await sending; });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(useChatStore.getState().status).toBe("offline");
  expect(useChatStore.getState().cursor).toBeNull();
});

test("cancel also interrupts a pending retry delay", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn(async () => new Response(streamOf(frame("thinking", 1, thinking))));
  vi.stubGlobal("fetch", fetchMock);
  const { result } = setupHook();
  let sending!: Promise<void>;
  await act(async () => { sending = result.current.sendMessage(args); await vi.advanceTimersByTimeAsync(0); });
  expect(useChatStore.getState().retryCount).toBe(1);
  await act(async () => { result.current.cancelStream(); await vi.runAllTimersAsync(); await sending; });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(useChatStore.getState().status).toBe("offline");
});


test("the first message survives navigation from a new chat to its saved session", async () => {
  const session = { id: "session", user_id: "user", title: "New session", initial_bin_ids: [], last_active_bin_ids: [] };
  const messages = [
    { id: "user-message", session_id: "session", user_id: "user", role: "user", content: "hello", bin_ids_used: [], citations: [], provider_metadata: {}, prompt_versions: {} },
    { ...done, id, user_id: "user", role: "assistant" },
  ];
  let completed = false;
  const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    if (url.includes("/chat/sessions/")) {
      completed = true;
      return new Response(streamOf(frame("thinking", 1, thinking) + frame("done", 2, done)));
    }
    if (url.endsWith("/messages")) return Response.json(completed ? messages : []);
    if (new URL(url).pathname.endsWith("/bins")) return Response.json([]);
    if (url.endsWith("/sessions") && init.method === "GET") return Response.json([session]);
    return Response.json(session);
  });
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/chat?new=1"]}><Routes>
    <Route path="/chat" element={<ChatPage />} />
    <Route path="/chat/:sessionId" element={<ChatPage />} />
  </Routes></MemoryRouter></QueryClientProvider>);
  fireEvent.change(screen.getByPlaceholderText("Ask a question about your bins..."), { target: { value: "hello" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(screen.getByText("Assistant")).toBeTruthy());
  expect(useChatStore.getState().status).toBe("idle");
  expect(fetchMock.mock.calls.filter(([url]) => url.includes("/chat/sessions/"))).toHaveLength(1);
});

test("access revocation clears partial source content and does not resume the revoked turn", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(streamOf(
    frame("token", 1, { text: "partial secret" }) +
    frame("citations", 2, { citations: [{ chunk_id: "source", chunk_excerpt: "secret" }], retrieval_mode: "grounded" }) +
    frame("error", 3, { code: "access_changed", message: "Access changed" })
  ))));
  const { result, client } = setupHook();
  client.setQueryData(["messages", "session"], [{ content: "cached source answer" }]);
  await act(async () => { await result.current.sendMessage(args); });
  expect(useChatStore.getState().draftAssistantText).toBe("");
  expect(useChatStore.getState().citations).toEqual([]);
  expect(useChatStore.getState().cursor).toBeNull();
  expect(client.getQueryData(["messages", "session"])).toEqual([]);
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("draft_reset clears prior attempt tokens and cancelStream clears per-session bucket", async () => {
  useChatStore.getState().setActiveSession("session-a");
  useChatStore.getState().appendDraft("hallucinated draft", "c1", "session-a");
  useChatStore.getState().appendTimelineEvent(
    { kind: "tool_call", id: "tc-1", name: "search_bins" },
    "c2",
    "session-a",
  );
  useChatStore.getState().resetDraft("c3", "session-a");
  expect(useChatStore.getState().draftAssistantText).toBe("");

  const { result } = setupHook();
  await act(async () => {
    result.current.cancelStream();
  });
  expect(useChatStore.getState().timelineEvents).toEqual([]);
  useChatStore.getState().setActiveSession("session-b");
  useChatStore.getState().setActiveSession("session-a");
  expect(useChatStore.getState().draftAssistantText).toBe("");
  expect(useChatStore.getState().timelineEvents).toEqual([]);
  expect(useChatStore.getState().status).toBe("offline");
});

test("useMessageViewModel rehydrates persisted tool_call and agent_handoff events from stream.events", async () => {
  const { useMessageViewModel } = await import("@/hooks/useChatStream");
  const { result } = renderHook(() =>
    useMessageViewModel([
      {
        id: "m1",
        session_id: "s1",
        user_id: "u1",
        role: "assistant",
        content: "Done",
        bin_ids_used: [],
        retrieval_mode: "grounded",
        citations: [],
        prompt_versions: {},
        provider_metadata: {
          thinking_steps: [],
          stream: {
            events: [
              { event: "tool_call", data: { id: "t1", name: "search_bins" }, ts: "2026-12-03T00:00:00Z" },
              { event: "agent_handoff", data: { id: "h1", agent_name: "Companion", status: "completed", detail: "Summarized" }, ts: "2026-12-03T00:00:01Z" },
            ],
          },
        },
      },
    ]),
  );
  expect(result.current[0].timelineEvents.map((e) => e.kind)).toEqual(["tool_call", "agent_handoff"]);
});
