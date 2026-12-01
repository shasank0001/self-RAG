import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { WorkspaceProvider } from "@/lib/workspace/context";
import { SettingsPage } from "@/pages/SettingsPage";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-mcp-ui" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("Settings API & MCP tab creates a scoped key, shows one-time secret + MCP config, and revokes", async () => {
  const bins = [
    {
      id: "bin-1",
      user_id: "user-mcp-ui",
      title: "Runbooks",
      vector_namespace: "ns_1",
      can_edit: true,
      can_manage: true,
    },
  ];
  let keys: Array<Record<string, unknown>> = [];
  const createdBodies: Array<Record<string, unknown>> = [];
  const revokedPaths: string[] = [];

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();

    if (pathname.endsWith("/api/v1/workspaces")) return Response.json([]);
    if (pathname.endsWith("/api/v1/bins")) return Response.json(bins);
    if (pathname.endsWith("/api/v1/api-keys") && method === "GET") {
      return Response.json(keys);
    }
    if (pathname.endsWith("/api/v1/api-keys") && method === "POST") {
      const payload = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      createdBodies.push(payload);
      const created = {
        id: "key-1",
        workspace_id: null,
        created_by: "user-mcp-ui",
        name: String(payload.name),
        key_prefix: "srk_abcd1234",
        scopes: ["read"],
        allowed_bin_ids: (payload.allowed_bin_ids as string[] | undefined) ?? null,
        expires_at: "2027-03-01T00:00:00Z",
        revoked_at: null,
        last_used_at: null,
        created_at: "2026-12-01T12:00:00Z",
        api_key: "srk_abcd1234_plaintext_once",
      };
      keys = [
        {
          id: created.id,
          workspace_id: created.workspace_id,
          created_by: created.created_by,
          name: created.name,
          key_prefix: created.key_prefix,
          scopes: created.scopes,
          allowed_bin_ids: created.allowed_bin_ids,
          expires_at: created.expires_at,
          revoked_at: created.revoked_at,
          last_used_at: created.last_used_at,
          created_at: created.created_at,
        },
      ];
      return Response.json(created, { status: 201 });
    }
    if (pathname.endsWith("/api/v1/api-keys/key-1") && method === "DELETE") {
      revokedPaths.push(pathname);
      keys = keys.map((k) => ({ ...k, revoked_at: "2026-12-01T12:05:00Z" }));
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

  fireEvent.click(screen.getByRole("button", { name: "API & MCP" }));
  await waitFor(() => expect(screen.getByText("MCP client configuration")).toBeTruthy());

  // Fill key name, select bin-1, submit.
  fireEvent.change(screen.getByPlaceholderText("Example: Cursor IDE"), {
    target: { value: "Cursor IDE" },
  });
  await waitFor(() => expect(screen.getByLabelText("Runbooks")).toBeTruthy());
  fireEvent.click(screen.getByLabelText("Runbooks"));
  fireEvent.click(screen.getByRole("button", { name: "Generate key" }));

  await waitFor(() => expect(createdBodies).toHaveLength(1));
  expect(createdBodies[0]).toMatchObject({
    name: "Cursor IDE",
    scopes: ["read"],
    allowed_bin_ids: ["bin-1"],
    expires_in_days: 90,
  });

  // One-time plaintext key is revealed AND injected into the MCP snippet.
  await waitFor(() =>
    expect(screen.getByDisplayValue("srk_abcd1234_plaintext_once")).toBeTruthy(),
  );
  expect(screen.getByText(/Bearer srk_abcd1234_plaintext_once/)).toBeTruthy();

  // Revoke via ConfirmDialog and confirm revealed key is cleared.
  fireEvent.click(screen.getByRole("button", { name: "Revoke Cursor IDE" }));
  await waitFor(() => expect(screen.getByRole("dialog")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Revoke key" }));
  await waitFor(() => expect(revokedPaths).toHaveLength(1));
  await waitFor(() =>
    expect(screen.queryByDisplayValue("srk_abcd1234_plaintext_once")).toBeNull(),
  );
});
