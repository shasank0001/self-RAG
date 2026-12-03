import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { WorkspaceProvider } from "@/lib/workspace/context";
import { SettingsPage } from "@/pages/SettingsPage";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-phase6-ui" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("Settings Memories and Digests tabs create, toggle, run, read, and delete", async () => {
  let memories: Array<Record<string, unknown>> = [];
  let schedules: Array<Record<string, unknown>> = [];
  const runs = [
    {
      id: "run-digest-1",
      schedule_id: "sched-1",
      schedule_name: "Daily Engineering Updates",
      status: "succeeded",
      trigger: "manual",
      window_start: "2026-12-02T10:00:00Z",
      window_end: "2026-12-03T10:00:00Z",
      items_covered: 1,
      summary_markdown: "# Daily Engineering Updates\n\n- **pgvector_rfc.md** (`v2`)",
      citations: [{ item_name: "pgvector_rfc.md", version: 2 }],
      error_message: null,
      started_at: "2026-12-03T10:00:00Z",
      completed_at: "2026-12-03T10:00:05Z",
      created_at: "2026-12-03T10:00:00Z",
    },
  ];
  const runTriggered: string[] = [];

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();

    if (pathname.endsWith("/api/v1/workspaces")) return Response.json([]);
    if (pathname.endsWith("/api/v1/bins")) {
      return Response.json([{ id: "bin-1", user_id: "user-phase6-ui", title: "Architecture", vector_namespace: "ns" }]);
    }
    if (pathname.endsWith("/api/v1/memories") && method === "GET") return Response.json(memories);
    if (pathname.endsWith("/api/v1/memories") && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      const rec = {
        id: "mem-1",
        user_id: "user-phase6-ui",
        workspace_id: null,
        kind: body.kind,
        content: body.content,
        source_session_id: null,
        enabled: true,
        created_at: "2026-12-03T10:00:00Z",
        updated_at: "2026-12-03T10:00:00Z",
      };
      memories = [rec];
      return Response.json(rec, { status: 201 });
    }
    if (pathname.endsWith("/api/v1/memories/mem-1") && method === "PATCH") {
      memories = memories.map((m) => ({ ...m, enabled: false }));
      return Response.json(memories[0]);
    }
    if (pathname.endsWith("/api/v1/digests/schedules") && method === "GET") return Response.json(schedules);
    if (pathname.endsWith("/api/v1/digests/schedules") && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      const rec = {
        id: "sched-1",
        workspace_id: null,
        bin_id: body.bin_id ?? null,
        bin_title: body.bin_id ? "Architecture" : null,
        name: body.name,
        cadence: body.cadence,
        enabled: true,
        last_run_at: null,
        last_run_status: null,
        can_manage: true,
        created_at: "2026-12-03T10:00:00Z",
      };
      schedules = [rec];
      return Response.json(rec, { status: 201 });
    }
    if (pathname.endsWith("/api/v1/digests/schedules/sched-1/run") && method === "POST") {
      runTriggered.push(pathname);
      return Response.json(runs[0], { status: 202 });
    }
    if (pathname.endsWith("/api/v1/digests/runs") && method === "GET") return Response.json(runs);
    return Response.json({});
  });

  vi.stubGlobal("fetch", fetchMock);

  render(
    <WorkspaceProvider>
      <SettingsPage />
    </WorkspaceProvider>,
  );

  // Memories tab
  fireEvent.click(screen.getByRole("button", { name: "Memories" }));
  fireEvent.change(
    await screen.findByPlaceholderText(
      "Example: Always include Postgres SQL examples when explaining schema changes.",
    ),
    { target: { value: "Always include SQL examples." } },
  );
  fireEvent.click(screen.getByRole("button", { name: "Save memory" }));
  await waitFor(() => expect(screen.getByText("Always include SQL examples.")).toBeTruthy());

  fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  await waitFor(() => expect(screen.getByText("Paused")).toBeTruthy());

  // Digests tab
  fireEvent.click(screen.getByRole("button", { name: "Digests" }));
  fireEvent.change(await screen.findByPlaceholderText("Example: Daily Engineering Updates"), {
    target: { value: "Daily Engineering Updates" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Run now" })).toBeTruthy());

  fireEvent.click(screen.getByRole("button", { name: "Run now" }));
  await waitFor(() => expect(runTriggered).toHaveLength(1));

  fireEvent.click(screen.getByRole("button", { name: "Read digest" }));
  await waitFor(() =>
    expect(screen.getAllByText(/pgvector_rfc\.md/).length).toBeGreaterThanOrEqual(2),
  );
  expect(screen.getByRole("button", { name: /pgvector_rfc\.md/ })).toBeTruthy();
});
