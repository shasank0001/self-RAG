import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { WorkspaceProvider } from "@/lib/workspace/context";
import { SettingsPage } from "@/pages/SettingsPage";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-s4" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/settings");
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
  // Input cleared after save so plaintext secret is never retained in DOM
  expect(
    (screen.getByLabelText("Anthropic API Key") as HTMLInputElement).value,
  ).toBe("");
});
