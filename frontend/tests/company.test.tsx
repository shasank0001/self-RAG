import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { WorkspaceProvider, useWorkspace } from "@/lib/workspace/context";
import {
  apiFetch,
  apiUpload,
  setApiWorkspace,
  streamPost,
} from "@/lib/api/client";
import { useChatStore } from "@/store/chatStore";

const identity = vi.hoisted(() => ({ userId: "user-a" }));
vi.mock("@clerk/react", () => ({ useAuth: () => identity }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

beforeEach(() => {
  setApiWorkspace(null);
  identity.userId = "user-a";
});
afterEach(() => {
  cleanup();
  setApiWorkspace(null);
  vi.unstubAllGlobals();
});

test("workspace header scopes JSON, upload, and streaming requests", async () => {
  const fetch = vi.fn(
    async () =>
      new Response("{}", { headers: { "Content-Type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetch);
  setApiWorkspace("company-a");
  await apiFetch("/bins");
  await apiUpload("/upload", new FormData());
  await streamPost("/chat", {});
  for (const call of fetch.mock.calls)
    expect(call[1].headers["X-Workspace-ID"]).toBe("company-a");
  setApiWorkspace(null);
  await apiFetch("/bins");
  expect(fetch.mock.calls[3][1].headers["X-Workspace-ID"]).toBeUndefined();
});

test("switching workspace aborts pending requests and streams", async () => {
  const signals: AbortSignal[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url, init) => {
      signals.push(init.signal);
      return new Response("{}");
    }),
  );
  setApiWorkspace("company-a");
  await apiFetch("/bins");
  await streamPost("/chat", {});
  setApiWorkspace("company-b");
  expect(signals.every((signal) => signal.aborted)).toBe(true);
});

function ScopeProbe() {
  const { workspace, selectWorkspace } = useWorkspace();
  const client = useQueryClient();
  const query = useQuery({
    queryKey: ["probe"],
    queryFn: () => apiFetch<{ name: string }>("/probe"),
  });
  return (
    <>
      <span data-testid="scope">{workspace?.name ?? "Personal"}</span>
      <span data-testid="data">{query.data?.name ?? "loading"}</span>
      <button
        onClick={() =>
          selectWorkspace({ id: "a", name: "Company A", role: "owner" })
        }
      >
        Switch
      </button>
      <button
        onClick={() =>
          client.setQueryData(["probe"], { name: "secret from A" })
        }
      >
        Cache
      </button>
    </>
  );
}

test("workspace switch creates a fresh query cache and clears transient chat state", async () => {
  let count = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () => new Response(JSON.stringify({ name: `response-${++count}` })),
    ),
  );
  render(
    <WorkspaceProvider>
      <ScopeProbe />
    </WorkspaceProvider>,
  );
  await waitFor(() =>
    expect(screen.getByTestId("data").textContent).toBe("response-1"),
  );
  fireEvent.click(screen.getByText("Cache"));
  useChatStore.getState().setActiveSession("old-session");
  useChatStore.getState().appendDraft("old answer", "cursor");
  fireEvent.click(screen.getByText("Switch"));
  await waitFor(() =>
    expect(screen.getByTestId("data").textContent).toBe("response-2"),
  );
  expect(useChatStore.getState().activeSessionId).toBeNull();
  expect(useChatStore.getState().draftAssistantText).toBe("");
});

test("account switch forgets selected company and cached content", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify({ name: "server" }))),
  );
  const view = render(
    <WorkspaceProvider>
      <ScopeProbe />
    </WorkspaceProvider>,
  );
  fireEvent.click(screen.getByText("Switch"));
  await waitFor(() =>
    expect(screen.getByTestId("scope").textContent).toBe("Company A"),
  );
  fireEvent.click(screen.getByText("Cache"));
  identity.userId = "user-b";
  await act(async () => {
    view.rerender(
      <WorkspaceProvider>
        <ScopeProbe />
      </WorkspaceProvider>,
    );
  });
  expect(screen.getByTestId("scope").textContent).toBe("Personal");
  await waitFor(() =>
    expect(screen.getByTestId("data").textContent).toBe("server"),
  );
});

test("API errors display the server message without dumping payload internals", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            error: { message: "Your role is read-only", code: "forbidden" },
          }),
          { status: 403 },
        ),
    ),
  );
  await expect(
    apiFetch("/write", { method: "POST", body: {} }),
  ).rejects.toThrow("Your role is read-only");
});

// The revision belongs to the opened form, even if a background refetch changes server data.
import { useEffect } from "react";
import { BinDetails } from "@/components/BinDetails";
function AccessHarness() {
  const { workspace, selectWorkspace } = useWorkspace();
  const client = useQueryClient();
  useEffect(() => {
    if (!workspace) selectWorkspace({ id: "a", name: "A", role: "owner" });
  }, [workspace, selectWorkspace]);
  return (
    <>
      <button
        onClick={() =>
          void client.invalidateQueries({ queryKey: ["bin-access"] })
        }
      >
        Refresh permissions
      </button>
      <BinDetails
        bin={{
          id: "bin",
          user_id: "owner",
          title: "Team",
          vector_namespace: "ns",
          workspace_id: "a",
          visibility: "private",
          can_edit: true,
          can_manage: true,
        }}
      />
    </>
  );
}

test("a dirty sharing form keeps its original revision across background refetches", async () => {
  let reads = 0;
  let submitted: Record<string, unknown> | null = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url, init) => {
      if (url.endsWith("/access") && init.method === "PUT") {
        submitted = JSON.parse(init.body);
        return new Response("{}");
      }
      if (url.endsWith("/access")) {
        reads += 1;
        return new Response(
          JSON.stringify({
            visibility: "private",
            grants: [],
            updated_at: `revision-${reads}`,
          }),
        );
      }
      return new Response("[]");
    }),
  );
  render(
    <WorkspaceProvider>
      <AccessHarness />
    </WorkspaceProvider>,
  );
  fireEvent.click(screen.getByText("Access"));
  await waitFor(() => expect(reads).toBe(1));
  await waitFor(() => expect(screen.getByLabelText("Visibility")).toBeTruthy());
  fireEvent.change(screen.getByLabelText("Visibility"), {
    target: { value: "workspace" },
  });
  fireEvent.click(screen.getByText("Refresh permissions"));
  await waitFor(() => expect(reads).toBe(2));
  fireEvent.click(screen.getByText("Save access"));
  await waitFor(() =>
    expect(submitted?.expected_updated_at).toBe("revision-1"),
  );
});

import { MemoryRouter } from "react-router-dom";
import { BinListPage } from "@/pages/BinListPage";
function ViewerHarness() {
  const { workspace, selectWorkspace } = useWorkspace();
  useEffect(() => {
    if (!workspace) selectWorkspace({ id: "a", name: "A", role: "viewer" });
  }, [workspace, selectWorkspace]);
  return (
    <MemoryRouter>
      <BinListPage />
    </MemoryRouter>
  );
}

test("viewers can find and download documents without creation, upload, or sharing controls", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url) => {
      if (new URL(url).pathname.endsWith("/bins"))
        return Response.json([
          {
            id: "bin",
            user_id: "owner",
            title: "Team handbook",
            workspace_id: "a",
            visibility: "workspace",
            can_edit: false,
            can_manage: false,
            vector_namespace: "ns",
          },
        ]);
      return Response.json([
        {
          id: "doc",
          name: "Handbook.txt",
          uploaded_by: "owner",
          created_at: "2026-10-24",
          status: "succeeded",
          chunk_count: 1,
          last_error: null,
        },
      ]);
    }),
  );
  render(
    <WorkspaceProvider>
      <ViewerHarness />
    </WorkspaceProvider>,
  );
  await waitFor(() => expect(screen.getByText("Handbook.txt")).toBeTruthy());
  expect(screen.getByRole("button", { name: "Download" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Create bin" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Choose files" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Access" })).toBeNull();
  expect(screen.getByText(/You have read-only access/)).toBeTruthy();
});

import { BinPicker } from "@/components/BinPicker";
test("a source removed from the visible picker can still be cleared explicitly", () => {
  const changed = vi.fn();
  render(
    <BinPicker bins={[]} selectedBinIds={["revoked-bin"]} onChange={changed} />,
  );
  expect(
    screen.getByText(/Some selected bins are not in this list/),
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Clear selected bins" }));
  expect(changed).toHaveBeenCalledWith([]);
});
