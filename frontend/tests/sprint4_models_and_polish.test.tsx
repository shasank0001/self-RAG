import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";

import App from "@/App";
import { BinDetails } from "@/components/BinDetails";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { MessageContent } from "@/components/MessageContent";
import { WorkspaceProvider } from "@/lib/workspace/context";
import { ChatPage } from "@/pages/ChatPage";
import { SettingsPage } from "@/pages/SettingsPage";
import { useChatStore } from "@/store/chatStore";
import type { BinRecord } from "@/types/chat";

vi.mock("@clerk/react", () => ({
  Show: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  SignInButton: () => <button type="button">Sign in</button>,
  SignUpButton: () => <button type="button">Sign up</button>,
  UserButton: () => <div>User</div>,
  useAuth: () => ({ userId: "user-s4" }),
}));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  delete document.documentElement.dataset.theme;
  window.history.replaceState(null, "", "/settings");
  useChatStore.getState().resetStreamState();
});

test("Settings Models & RAG tab loads effective config, saves provider/mode/encrypted key, and masks secrets", async () => {
  const savedPayloads: Array<Record<string, unknown>> = [];
  let currentSettings = {
    scope: "personal",
    workspace_id: null,
    can_manage: true,
    llm_provider: null as string | null,
    llm_model: null as string | null,
    llm_base_url: null as string | null,
    embedding_provider: null as string | null,
    embedding_model: null as string | null,
    embedding_dimensions: null as number | null,
    reranker_provider: null as string | null,
    reranker_model: null as string | null,
    default_verification_mode: "balanced",
    retrieval_top_k: null as number | null,
    effective_llm_provider: "openrouter",
    effective_llm_model: "openai/gpt-5.4-mini",
    effective_embedding_provider: "openrouter",
    effective_embedding_model: "openai/text-embedding-3-small",
    effective_embedding_dimensions: 1536,
    effective_reranker_provider: "onnx",
    effective_reranker_model: "ms-marco-MiniLM-L-12-v2",
    effective_retrieval_top_k: 5,
    configured_keys: {
      openai: false,
      anthropic: false,
      gemini: false,
      openrouter: false,
      cerebras: false,
      cohere: false,
      jina: false,
      openai_compatible: false,
    },
    env_keys: {
      openai: false,
      anthropic: false,
      gemini: false,
      openrouter: true,
      cerebras: false,
      cohere: false,
      jina: false,
      openai_compatible: false,
    },
    updated_at: null as string | null,
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const pathname = new URL(url).pathname;
      const method = (init?.method ?? "GET").toUpperCase();
      if (pathname.endsWith("/api/v1/workspaces")) {
        return Response.json([]);
      }
      if (pathname.endsWith("/api/v1/settings/ai") && method === "GET") {
        return Response.json(currentSettings);
      }
      if (pathname.endsWith("/api/v1/settings/ai") && method === "PUT") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        savedPayloads.push(body);
        const apiKeys = (body.api_keys as Record<string, string> | undefined) ?? {};
        currentSettings = {
          ...currentSettings,
          llm_provider: (body.llm_provider as string | null) ?? null,
          llm_model: (body.llm_model as string | null) ?? null,
          default_verification_mode:
            (body.default_verification_mode as string) ?? "balanced",
          retrieval_top_k: (body.retrieval_top_k as number | null) ?? null,
          effective_llm_provider:
            (body.llm_provider as string) || currentSettings.effective_llm_provider,
          effective_llm_model:
            (body.llm_model as string) || currentSettings.effective_llm_model,
          effective_retrieval_top_k:
            (body.retrieval_top_k as number) || currentSettings.effective_retrieval_top_k,
          configured_keys: {
            ...currentSettings.configured_keys,
            ...(apiKeys.anthropic ? { anthropic: true } : {}),
          },
          updated_at: "2026-12-12T10:00:00Z",
        };
        return Response.json(currentSettings);
      }
      return Response.json({});
    }),
  );

  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={qc}>
      <WorkspaceProvider>
        <SettingsPage />
      </WorkspaceProvider>
    </QueryClientProvider>,
  );

  fireEvent.click(screen.getByRole("button", { name: "Models & RAG" }));

  const providerSelect = await screen.findByLabelText("LLM Provider");
  fireEvent.change(providerSelect, { target: { value: "anthropic" } });
  fireEvent.change(screen.getByLabelText("LLM Model"), {
    target: { value: "claude-3-5-sonnet-latest" },
  });
  fireEvent.change(screen.getByLabelText("Default Verification Mode"), {
    target: { value: "strict" },
  });
  fireEvent.change(screen.getByLabelText("Retrieval Top-K"), {
    target: { value: "10" },
  });
  fireEvent.change(screen.getByLabelText("Anthropic API Key"), {
    target: { value: "sk-ant-ui-test" },
  });

  fireEvent.click(screen.getByRole("button", { name: "Save AI settings" }));

  await waitFor(() => {
    expect(screen.getByText(/Models & RAG pipeline settings saved/i)).toBeTruthy();
  });

  expect(savedPayloads).toHaveLength(1);
  expect(savedPayloads[0]).toMatchObject({
    llm_provider: "anthropic",
    llm_model: "claude-3-5-sonnet-latest",
    default_verification_mode: "strict",
    retrieval_top_k: 10,
    api_keys: { anthropic: "sk-ant-ui-test" },
  });
  expect(screen.getByText("Configured")).toBeTruthy();
  expect(
    (screen.getByLabelText("Anthropic API Key") as HTMLInputElement).value,
  ).toBe("");
});

test("Dark mode toggle sets data-theme='dark' and persists to localStorage", () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json([])),
  );
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <WorkspaceProvider>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route path="/" element={<App />}>
              <Route index element={<div>Home</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </WorkspaceProvider>
    </QueryClientProvider>,
  );

  const toggle = screen.getByRole("button", { name: /switch to dark mode/i });
  fireEvent.click(toggle);
  expect(document.documentElement.dataset.theme).toBe("dark");
  expect(window.localStorage.getItem("atlas-theme")).toBe("dark");

  const lightToggle = screen.getByRole("button", { name: /switch to light mode/i });
  fireEvent.click(lightToggle);
  expect(document.documentElement.dataset.theme).toBe("light");
  expect(window.localStorage.getItem("atlas-theme")).toBe("light");
});

test("BinDetails supports pasted-text ingestion, bin rename + contextual toggle, and confirmed delete", async () => {
  const requests: Array<{ method: string; path: string; body?: unknown }> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const pathname = new URL(url).pathname;
      const method = (init?.method ?? "GET").toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ method, path: pathname, body });
      if (pathname.endsWith("/documents")) return Response.json([]);
      if (pathname.endsWith("/items/text") && method === "POST") {
        return Response.json(
          {
            job_id: "job-1",
            item_id: "item-1",
            bin_id: "bin-1",
            status: "queued",
            attempt_count: 0,
            max_attempts: 3,
          },
          { status: 202 },
        );
      }
      if (pathname.endsWith("/api/v1/bins/bin-1") && method === "PATCH") {
        return Response.json({
          id: "bin-1",
          user_id: "u1",
          title: (body as { title?: string })?.title ?? "Renamed",
          description: (body as { description?: string })?.description ?? null,
          vector_namespace: "ns-1",
          contextual_retrieval_enabled: Boolean(
            (body as { contextual_retrieval_enabled?: boolean })
              ?.contextual_retrieval_enabled,
          ),
          can_edit: true,
          can_manage: true,
        });
      }
      if (pathname.endsWith("/api/v1/bins/bin-1") && method === "DELETE") {
        return new Response(null, { status: 204 });
      }
      return Response.json([]);
    }),
  );

  const bin: BinRecord = {
    id: "bin-1",
    user_id: "u1",
    title: "Engineering Docs",
    description: "Initial notes",
    vector_namespace: "ns-1",
    contextual_retrieval_enabled: false,
    can_edit: true,
    can_manage: true,
  };

  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <WorkspaceProvider>
        <BinDetails bin={bin} />
      </WorkspaceProvider>
    </QueryClientProvider>,
  );

  // 1. Paste text ingestion
  fireEvent.click(screen.getByRole("button", { name: "Paste text" }));
  fireEvent.change(screen.getByLabelText(/document title/i), {
    target: { value: "runbook.md" },
  });
  fireEvent.change(screen.getByLabelText(/text or markdown content/i), {
    target: { value: "Restart worker with systemctl." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Ingest pasted text" }));

  await waitFor(() => {
    expect(screen.getByText(/Pasted text queued for ingestion/i)).toBeTruthy();
  });
  expect(
    requests.find((r) => r.method === "POST" && r.path.endsWith("/items/text"))
      ?.body,
  ).toEqual({
    text: "Restart worker with systemctl.",
    source_name: "runbook.md",
  });

  // 2. Rename & toggle contextual retrieval
  fireEvent.click(screen.getByRole("button", { name: "Bin settings" }));
  fireEvent.change(screen.getByLabelText("Edit bin name"), {
    target: { value: "Platform RFCs" },
  });
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Save bin" }));

  await waitFor(() => {
    expect(screen.getByText(/Bin settings updated/i)).toBeTruthy();
  });
  expect(
    requests.find((r) => r.method === "PATCH" && r.path.endsWith("/bins/bin-1"))
      ?.body,
  ).toEqual({
    title: "Platform RFCs",
    description: "Initial notes",
    contextual_retrieval_enabled: true,
  });

  // 3. Delete bin via ConfirmDialog
  fireEvent.click(screen.getByRole("button", { name: "Delete bin" }));
  const dialog = await screen.findByRole("dialog");
  const confirmBtn = Array.from(dialog.querySelectorAll("button")).find((b) =>
    /delete bin/i.test(b.textContent ?? ""),
  );
  expect(confirmBtn).toBeTruthy();
  fireEvent.click(confirmBtn!);

  await waitFor(() => {
    expect(
      requests.some((r) => r.method === "DELETE" && r.path.endsWith("/bins/bin-1")),
    ).toBe(true);
  });
});

test("MessageContent highlights fenced code blocks with language badge and syntax tokens", () => {
  const md = [
    "```python",
    "# compute total",
    'async def hello(): return "world" + str(42)',
    "```",
  ].join("\n");

  const { container } = render(<MessageContent content={md} />);
  expect(container.querySelector(".code-lang-badge")?.textContent).toBe("python");
  expect(container.querySelector(".tok-comment")?.textContent).toContain("# compute total");
  expect(container.querySelector(".tok-keyword")?.textContent).toBe("async");
  expect(container.querySelector(".tok-string")?.textContent).toBe('"world"');
  expect(container.querySelector(".tok-number")?.textContent).toBe("42");
});

test("ChatPage renders Export Markdown and Regenerate on latest assistant reply", async () => {
  const createdUrls: string[] = [];
  const origCreateObjUrl = URL.createObjectURL;
  const origRevokeObjUrl = URL.revokeObjectURL;
  const origScrollTo = HTMLElement.prototype.scrollTo;
  HTMLElement.prototype.scrollTo = vi.fn();
  URL.createObjectURL = vi.fn(() => {
    createdUrls.push("blob:chat-export");
    return "blob:chat-export";
  });
  URL.revokeObjectURL = vi.fn();

  const streamPayloads: Array<Record<string, unknown>> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const pathname = new URL(url).pathname;
      const method = (init?.method ?? "GET").toUpperCase();
      if (pathname.endsWith("/api/v1/workspaces")) return Response.json([]);
      if (pathname.endsWith("/api/v1/bins")) return Response.json([]);
      if (pathname.endsWith("/api/v1/a2a/peers")) return Response.json([]);
      if (pathname.endsWith("/api/v1/memories")) return Response.json([]);
      if (pathname.endsWith("/api/v1/sessions/sess-1") && method === "GET") {
        return Response.json({
          id: "sess-1",
          title: "Architecture Q&A",
          last_active_bin_ids: [],
          created_at: "2026-12-12T00:00:00Z",
          updated_at: "2026-12-12T00:00:00Z",
        });
      }
      if (pathname.endsWith("/api/v1/sessions/sess-1/messages")) {
        return Response.json([
          {
            id: "m-1",
            session_id: "sess-1",
            role: "user",
            content: "How does strict mode work?",
            bin_ids_used: [],
            retrieval_mode: null,
            citations: [],
            provider_metadata: {},
            created_at: "2026-12-12T00:00:01Z",
          },
          {
            id: "m-2",
            session_id: "sess-1",
            role: "assistant",
            content: "Strict mode enforces mandatory abstention [1].",
            bin_ids_used: [],
            retrieval_mode: "grounded",
            citations: [
              {
                item_name: "pipeline.md",
                chunk_excerpt: "Strict mode enforces abstention.",
                bin_title: "Docs",
                chunk_id: "c-1",
                citation_index: 1,
              },
            ],
            provider_metadata: { grounded: true, verification_mode: "strict" },
            created_at: "2026-12-12T00:00:02Z",
          },
        ]);
      }
      if (
        pathname.endsWith("/api/v1/chat/sessions/sess-1/message") &&
        method === "POST"
      ) {
        streamPayloads.push(JSON.parse(String(init?.body ?? "{}")));
        return new Response(
          'id: m-3:1\nevent: final\ndata: {"message_id":"m-3","content":"Regenerated answer.","citations":[],"retrieval_mode":"grounded","grounded":true,"abstained":false,"verification_mode":"balanced"}\n\n',
          { status: 200, headers: { "content-type": "text/event-stream" } },
        );
      }
      return Response.json({});
    }),
  );

  try {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <WorkspaceProvider>
          <MemoryRouter initialEntries={["/chat/sess-1"]}>
            <Routes>
              <Route path="/chat/:sessionId" element={<ChatPage />} />
            </Routes>
          </MemoryRouter>
        </WorkspaceProvider>
      </QueryClientProvider>,
    );

    const exportBtn = await screen.findByRole("button", {
      name: "Export Markdown",
    });
    fireEvent.click(exportBtn);
    expect(createdUrls).toEqual(["blob:chat-export"]);

    const regenBtn = screen.getByRole("button", { name: "Regenerate" });
    fireEvent.click(regenBtn);
    await waitFor(() => {
      expect(streamPayloads).toHaveLength(1);
    });
    expect(streamPayloads[0]).toMatchObject({
      message: "How does strict mode work?",
    });
  } finally {
    URL.createObjectURL = origCreateObjUrl;
    URL.revokeObjectURL = origRevokeObjUrl;
    HTMLElement.prototype.scrollTo = origScrollTo;
  }
});

test("ConfirmDialog traps Tab and Shift+Tab focus and restores focus on close", () => {
  const onCancel = vi.fn();
  const onConfirm = vi.fn();
  const trigger = document.createElement("button");
  trigger.textContent = "Open";
  document.body.appendChild(trigger);
  trigger.focus();

  const { rerender } = render(
    <ConfirmDialog
      open
      title="Confirm action"
      description="Are you sure?"
      confirmLabel="Proceed"
      onCancel={onCancel}
      onConfirm={onConfirm}
    />,
  );

  const cancelBtn = screen.getByRole("button", { name: "Cancel" });
  const confirmBtn = screen.getByRole("button", { name: "Proceed" });

  expect(document.activeElement).toBe(cancelBtn);

  // Shift+Tab from first button wraps to last button
  fireEvent.keyDown(window, { key: "Tab", shiftKey: true });
  expect(document.activeElement).toBe(confirmBtn);

  // Tab from last button wraps back to first button
  fireEvent.keyDown(window, { key: "Tab", shiftKey: false });
  expect(document.activeElement).toBe(cancelBtn);

  rerender(
    <ConfirmDialog
      open={false}
      title="Confirm action"
      description="Are you sure?"
      confirmLabel="Proceed"
      onCancel={onCancel}
      onConfirm={onConfirm}
    />,
  );
  expect(document.activeElement).toBe(trigger);
  trigger.remove();
});
