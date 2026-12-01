import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { WorkspaceProvider } from "@/lib/workspace/context";
import { SettingsPage } from "@/pages/SettingsPage";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-a2a-ui" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("Settings Agents (A2A) tab registers a peer, enforces approval before delegation, and deletes", async () => {
  let peers: Array<Record<string, unknown>> = [];
  const delegatedPayloads: Array<Record<string, unknown>> = [];
  const deletedPaths: string[] = [];

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();

    if (pathname.endsWith("/api/v1/workspaces")) return Response.json([]);
    if (pathname.endsWith("/api/v1/a2a/peers") && method === "GET") {
      return Response.json(peers);
    }
    if (pathname.endsWith("/api/v1/a2a/peers") && method === "POST") {
      const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      const created = {
        id: "peer-1",
        workspace_id: null,
        name: String(payload.name || "Research Companion"),
        agent_card_url: String(payload.agent_card_url),
        endpoint_url: "http://companion-agent:8010/a2a",
        has_auth_header: false,
        key_hint: null,
        enabled: true,
        require_approval: Boolean(payload.require_approval),
        capabilities: {},
        skills: [{ id: "research", name: "Engineering Research" }],
        last_discovered_at: "2026-12-01T12:00:00Z",
        created_at: "2026-12-01T12:00:00Z",
        updated_at: "2026-12-01T12:00:00Z",
      };
      peers = [created];
      return Response.json(created, { status: 201 });
    }
    if (pathname.endsWith("/api/v1/a2a/peers/peer-1/delegate") && method === "POST") {
      const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      delegatedPayloads.push(payload);
      return Response.json({
        peer_id: "peer-1",
        peer_name: "Research Companion",
        task_id: "t-1",
        state: "completed",
        text: "Companion Research Summary: HNSW tuning notes.",
        data: [],
      });
    }
    if (pathname.endsWith("/api/v1/a2a/peers/peer-1") && method === "DELETE") {
      deletedPaths.push(pathname);
      peers = [];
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

  fireEvent.click(screen.getByRole("button", { name: "Agents (A2A)" }));
  await waitFor(() =>
    expect(screen.getByText("http://localhost:8000/.well-known/agent.json")).toBeTruthy(),
  );

  // Register companion peer
  fireEvent.change(
    screen.getByPlaceholderText("http://companion-agent:8010/.well-known/agent.json"),
    { target: { value: "http://companion-agent:8010/.well-known/agent.json" } },
  );
  fireEvent.click(screen.getByRole("button", { name: "Discover & register peer" }));
  await waitFor(() => expect(screen.getByText("Research Companion")).toBeTruthy());

  // Open delegation drawer — submit button stays disabled until approval is checked
  fireEvent.click(screen.getByRole("button", { name: "Delegate task" }));
  fireEvent.change(
    screen.getByPlaceholderText("Ask the external agent to research or analyze a topic..."),
    { target: { value: "Share pgvector HNSW tuning notes" } },
  );
  const sendBtn = screen.getByRole("button", { name: "Send A2A task" }) as HTMLButtonElement;
  expect(sendBtn.disabled).toBe(true);

  fireEvent.click(
    screen.getByLabelText("I approve sending this prompt to external agent Research Companion"),
  );
  expect(sendBtn.disabled).toBe(false);
  fireEvent.click(sendBtn);

  await waitFor(() => expect(delegatedPayloads).toHaveLength(1));
  expect(delegatedPayloads[0]).toMatchObject({
    message: "Share pgvector HNSW tuning notes",
    approved: true,
  });
  await waitFor(() =>
    expect(screen.getByText(/Companion Research Summary: HNSW tuning notes/)).toBeTruthy(),
  );

  // Delete peer via ConfirmDialog
  fireEvent.click(screen.getByRole("button", { name: "Delete Research Companion" }));
  await waitFor(() => expect(screen.getByRole("dialog")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Delete peer" }));
  await waitFor(() => expect(deletedPaths).toHaveLength(1));
});
