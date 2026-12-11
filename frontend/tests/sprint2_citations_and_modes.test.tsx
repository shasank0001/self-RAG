import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { MessageContent } from "@/components/MessageContent";
import { ChatPage } from "@/pages/ChatPage";
import { useChatStore } from "@/store/chatStore";

vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

const SESSION_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
const BIN_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb";
const ITEM_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc";

const bytes = (text: string) => new TextEncoder().encode(text);
const streamOf = (text: string) =>
  new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(bytes(text));
      controller.close();
    },
  });

beforeEach(() => {
  useChatStore.getState().resetStreamState();
  Object.defineProperty(HTMLElement.prototype, "scrollTo", { configurable: true, value: vi.fn() });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("inline [1] citation superscript opens SourcePreviewDrawer and verification badges render", async () => {
  const session = {
    id: SESSION_ID,
    user_id: "user-1",
    title: "Verification test",
    initial_bin_ids: [BIN_ID],
    last_active_bin_ids: [BIN_ID],
  };

  const messages = [
    {
      id: "msg-verified",
      session_id: SESSION_ID,
      user_id: "user-1",
      role: "assistant",
      content: "Postgres HNSW indexes accelerate cosine search [1]. Code sample: `arr[1]`.",
      bin_ids_used: [BIN_ID],
      retrieval_mode: "grounded",
      citations: [
        {
          citation_index: 1,
          item_name: "pgvector_guide.md",
          chunk_excerpt: "HNSW builds a navigable graph for fast cosine search.",
          bin_title: "Database Bin",
          chunk_id: "chunk-hnsw-1",
          bin_id: BIN_ID,
          item_id: ITEM_ID,
          version: 1,
        },
      ],
      provider_metadata: { grounded: true, abstained: false, verification_mode: "balanced" },
      prompt_versions: { answer_generator: "v2" },
    },
    {
      id: "msg-unverified",
      session_id: SESSION_ID,
      user_id: "user-1",
      role: "assistant",
      content: "Partially supported draft.",
      bin_ids_used: [BIN_ID],
      retrieval_mode: "grounded",
      citations: [],
      provider_metadata: { grounded: false, abstained: false, grounding_unverified: true },
      prompt_versions: {},
    },
    {
      id: "msg-abstained",
      session_id: SESSION_ID,
      user_id: "user-1",
      role: "assistant",
      content: "I cannot provide a verified answer because the selected knowledge bins do not contain sufficient grounded evidence.",
      bin_ids_used: [BIN_ID],
      retrieval_mode: "grounded",
      citations: [],
      provider_metadata: { grounded: false, abstained: true, verification_mode: "strict" },
      prompt_versions: {},
    },
  ];

  const previewResponse = {
    id: ITEM_ID,
    bin_id: BIN_ID,
    name: "pgvector_guide.md",
    source_type: "upload",
    media_type: "text/markdown",
    version: 1,
    change_note: null,
    uploaded_by: "user-1",
    created_at: "2026-12-11T00:00:00Z",
    updated_at: "2026-12-11T00:00:00Z",
    chunk_count: 1,
    status: "ready",
    last_error: null,
    highlighted_chunk_id: "chunk-hnsw-1",
    chunks: [
      {
        chunk_id: "chunk-hnsw-1",
        chunk_index: 0,
        text: "HNSW builds a navigable graph for fast cosine search.",
      },
    ],
    versions: [],
  };

  let previewUrlRequested = "";
  const fetchMock = vi.fn(async (url: string) => {
    if (url.includes(`/bins/${BIN_ID}/documents/${ITEM_ID}/preview`)) {
      previewUrlRequested = url;
      return Response.json(previewResponse);
    }
    if (url.endsWith(`/sessions/${SESSION_ID}/messages`)) return Response.json(messages);
    if (url.endsWith(`/sessions/${SESSION_ID}`)) return Response.json(session);
    if (url.includes("/bins")) {
      return Response.json([{ id: BIN_ID, user_id: "user-1", title: "Database Bin", vector_namespace: "ns-db" }]);
    }
    if (url.includes("/memories") || url.includes("/a2a/peers")) return Response.json([]);
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetchMock);

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/chat/${SESSION_ID}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  // Badges for Verified, Unverified grounding, and Abstained all render cleanly
  expect(await screen.findByText("Verified")).toBeTruthy();
  expect(screen.getByText("Unverified grounding")).toBeTruthy();
  expect(screen.getByText("Abstained")).toBeTruthy();

  // Inline code `arr[1]` stays plain text inside <code> while prose [1] becomes a clickable button
  const inlineButton = screen.getByRole("button", { name: /Inspect citation 1: pgvector_guide\.md/i });
  expect(inlineButton.textContent).toBe("[1]");
  expect(screen.getByText("arr[1]").tagName).toBe("CODE");

  fireEvent.click(inlineButton);

  await waitFor(() => {
    expect(previewUrlRequested).toContain(`chunk_id=chunk-hnsw-1`);
  });
  expect(await screen.findByRole("dialog")).toBeTruthy();
});

test("verification mode selector sends chosen verification_mode in chat turn payload", async () => {
  const session = {
    id: SESSION_ID,
    user_id: "user-1",
    title: "Mode test",
    initial_bin_ids: [BIN_ID],
    last_active_bin_ids: [BIN_ID],
  };

  let sentPayload: Record<string, unknown> | null = null;
  const doneFrame = `event: done\nid: m1:1\ndata: ${JSON.stringify({
    id: "m1:1",
    event: "done",
    data: {
      message_id: "m1",
      session_id: SESSION_ID,
      content: "Verified answer [1].",
      retrieval_mode: "grounded",
      grounded: true,
      abstained: false,
      verification_mode: "strict",
      confidence: 0.9,
      citations: [],
      bin_ids_used: [BIN_ID],
      provider_metadata: { grounded: true, abstained: false, verification_mode: "strict" },
      prompt_versions: {},
    },
  })}\n\n`;

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes(`/chat/sessions/${SESSION_ID}/message`)) {
      sentPayload = JSON.parse(String(init?.body ?? "{}"));
      return new Response(streamOf(doneFrame));
    }
    if (url.endsWith(`/sessions/${SESSION_ID}/messages`)) return Response.json([]);
    if (url.endsWith(`/sessions/${SESSION_ID}`)) return Response.json(session);
    if (url.includes("/bins")) {
      return Response.json([{ id: BIN_ID, user_id: "user-1", title: "Policies", vector_namespace: "ns-pol" }]);
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetchMock);

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/chat/${SESSION_ID}`]}>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const strictBtn = await screen.findByRole("button", { name: "Strict" });
  fireEvent.click(strictBtn);
  expect(strictBtn.getAttribute("aria-pressed")).toBe("true");

  const input = screen.getByLabelText("Ask a question about your bins");
  fireEvent.change(input, { target: { value: "Verify PTO carryover limit" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));

  await waitFor(() => {
    expect(sentPayload).not.toBeNull();
  });
  expect(sentPayload?.verification_mode).toBe("strict");
});

test("MessageContent does not mis-map pruned citation indices and renders multi-citations", () => {
  const onInspect = vi.fn();
  const prunedCitations = [
    {
      item_name: "second_doc.md",
      chunk_excerpt: "Chunk 2 excerpt",
      bin_title: "Eng",
      chunk_id: "chunk-2",
      citation_index: 2,
      bin_id: BIN_ID,
      item_id: "item-2",
    },
  ];
  render(
    <MessageContent
      content="See [1] and [1, 2] for details."
      citations={prunedCitations}
      onInspectCitation={onInspect}
    />,
  );
  // [1] was pruned and must NOT accidentally map to citations[0] (which has citation_index: 2).
  expect(screen.queryByRole("button", { name: /Inspect citation 1/i })).toBeNull();
  const btn2 = screen.getByRole("button", { name: /Inspect citation 2: second_doc\.md/i });
  fireEvent.click(btn2);
  expect(onInspect).toHaveBeenCalledWith(expect.objectContaining({ chunk_id: "chunk-2", citation_index: 2 }));
});
