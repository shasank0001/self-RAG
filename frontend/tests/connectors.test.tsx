import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { WorkspaceProvider } from "@/lib/workspace/context";
import { SettingsPage } from "@/pages/SettingsPage";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-connectors" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("Settings Sources tab lists connectors, creates a web crawler, triggers sync, shows runs, and confirms delete", async () => {
  const bins = [
    {
      id: "bin-eng",
      user_id: "user-connectors",
      title: "Engineering Docs",
      vector_namespace: "ns_eng",
      can_edit: true,
      can_manage: true,
    },
  ];
  let connectors = [
    {
      id: "conn-1",
      workspace_id: null,
      bin_id: "bin-eng",
      bin_title: "Engineering Docs",
      provider: "notion",
      name: "Team Wiki",
      config: {},
      sync_schedule: "daily",
      enabled: true,
      has_credentials: true,
      key_hint: "••••9876",
      last_synced_at: "2026-12-01T10:00:00Z",
      last_sync_status: "succeeded",
      last_error: null,
      can_edit: true,
      created_at: "2026-12-01T09:00:00Z",
      updated_at: "2026-12-01T10:00:00Z",
    },
  ];
  const runs = [
    {
      id: "run-1",
      connector_id: "conn-1",
      status: "succeeded",
      trigger: "manual",
      items_added: 2,
      items_updated: 1,
      items_deleted: 1,
      items_skipped: 4,
      error_message: null,
      started_at: "2026-12-01T09:59:00Z",
      completed_at: "2026-12-01T10:00:00Z",
      created_at: "2026-12-01T09:59:00Z",
    },
  ];

  const createdPayloads: Array<Record<string, unknown>> = [];
  const syncCalls: string[] = [];
  const deleteCalls: string[] = [];

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();

    if (pathname.endsWith("/api/v1/workspaces")) {
      return Response.json([]);
    }
    if (pathname.endsWith("/api/v1/bins")) {
      return Response.json(bins);
    }
    if (pathname.endsWith("/api/v1/connectors") && method === "GET") {
      return Response.json(connectors);
    }
    if (pathname.endsWith("/api/v1/connectors") && method === "POST") {
      const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      createdPayloads.push(payload);
      const created = {
        id: "conn-2",
        workspace_id: null,
        bin_id: String(payload.bin_id),
        bin_title: "Engineering Docs",
        provider: String(payload.provider),
        name: String(payload.name),
        config: (payload.config as Record<string, unknown>) ?? {},
        sync_schedule: String(payload.sync_schedule ?? "manual"),
        enabled: true,
        has_credentials: false,
        key_hint: null,
        last_synced_at: null,
        last_sync_status: null,
        last_error: null,
        can_edit: true,
        created_at: "2026-12-01T12:00:00Z",
        updated_at: "2026-12-01T12:00:00Z",
      };
      connectors = [created, ...connectors];
      return Response.json(created, { status: 201 });
    }
    if (pathname.endsWith("/api/v1/connectors/conn-1/sync") && method === "POST") {
      syncCalls.push(pathname);
      return Response.json({ ...runs[0], id: "run-2", status: "queued" }, { status: 202 });
    }
    if (pathname.endsWith("/api/v1/connectors/conn-1/runs") && method === "GET") {
      return Response.json(runs);
    }
    if (pathname.endsWith("/api/v1/connectors/conn-1") && method === "DELETE") {
      deleteCalls.push(pathname);
      connectors = connectors.filter((item) => item.id !== "conn-1");
      return new Response(null, { status: 204 });
    }
    return Response.json({});
  });

  vi.stubGlobal("fetch", fetchMock);

  render(
    <WorkspaceProvider>
      <SettingsPage />
    </WorkspaceProvider>,
  );

  fireEvent.click(screen.getByRole("button", { name: "Sources" }));

  await waitFor(() => expect(screen.getByText("Team Wiki")).toBeTruthy());
  expect(screen.getByText(/Credential stored \(••••9876\)/)).toBeTruthy();

  // Trigger manual sync
  fireEvent.click(screen.getByRole("button", { name: "Sync now" }));
  await waitFor(() => expect(syncCalls).toHaveLength(1));

  // Expand run history
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  await waitFor(() =>
    expect(screen.getByText(/\+2 added · ~1 updated · -1 removed · 4 unchanged/)).toBeTruthy(),
  );

  // Add a Web crawler source
  fireEvent.change(screen.getByPlaceholderText("Example: FastAPI Docs"), {
    target: { value: "FastAPI Docs" },
  });
  fireEvent.change(screen.getByPlaceholderText("https://docs.example.com/guide"), {
    target: { value: "https://fastapi.tiangolo.com/tutorial/" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Add source" }));

  await waitFor(() => expect(createdPayloads).toHaveLength(1));
  expect(createdPayloads[0]).toMatchObject({
    bin_id: "bin-eng",
    provider: "web",
    name: "FastAPI Docs",
    config: {
      url: "https://fastapi.tiangolo.com/tutorial/",
      mode: "crawl",
      max_pages: 15,
    },
  });
  await waitFor(() => expect(screen.getByText("FastAPI Docs")).toBeTruthy());

  // Delete Team Wiki via ConfirmDialog
  const deleteButtons = screen.getAllByRole("button", { name: "Delete" });
  fireEvent.click(deleteButtons[1]!);
  await waitFor(() => expect(screen.getByRole("dialog")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Delete source" }));
  await waitFor(() => expect(deleteCalls).toHaveLength(1));
});
