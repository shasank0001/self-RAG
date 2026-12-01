import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { BinDetails } from "@/components/BinDetails";
import { CitationPanel } from "@/components/CitationPanel";
import { SourcePreviewDrawer } from "@/components/SourcePreviewDrawer";
import { WorkspaceProvider } from "@/lib/workspace/context";

vi.mock("@clerk/react", () => ({ useAuth: () => ({ userId: "user-lifecycle" }) }));
vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("SourcePreviewDrawer loads preview, highlights cited chunk, and shows version history", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        id: "doc-1",
        bin_id: "bin-1",
        name: "oncall_runbook.md",
        source_type: "upload",
        media_type: "text/plain",
        version: 2,
        change_note: "Added failover checklist",
        uploaded_by: "user-12345678",
        created_at: "2026-11-01T10:00:00Z",
        updated_at: "2026-11-02T10:00:00Z",
        chunk_count: 2,
        status: "succeeded",
        last_error: null,
        highlighted_chunk_id: "chunk-2",
        chunks: [
          { chunk_id: "chunk-1", chunk_index: 0, text: "Step 1: Verify alerts." },
          { chunk_id: "chunk-2", chunk_index: 1, text: "Step 2: Promote read replica." },
        ],
        versions: [
          {
            id: "ver-2",
            version_number: 2,
            source_name: "oncall_runbook.md",
            uploaded_by: "user-12345678",
            chunk_count: 2,
            change_note: "Added failover checklist",
            status: "ready",
            created_at: "2026-11-02T10:00:00Z",
          },
          {
            id: "ver-1",
            version_number: 1,
            source_name: "oncall_runbook.md",
            uploaded_by: "user-12345678",
            chunk_count: 1,
            change_note: null,
            status: "superseded",
            created_at: "2026-11-01T10:00:00Z",
          },
        ],
      }),
    ),
  );

  const onClose = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <SourcePreviewDrawer
        binId="bin-1"
        itemId="doc-1"
        chunkId="chunk-2"
        onClose={onClose}
      />
    </QueryClientProvider>,
  );

  await waitFor(() => expect(screen.getByText("oncall_runbook.md")).toBeTruthy());
  expect(screen.getByText("Cited passage")).toBeTruthy();
  expect(screen.getByText("Step 2: Promote read replica.")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: /Version history \(2\)/ }));
  expect(screen.getByText("v1")).toBeTruthy();

  fireEvent.keyDown(window, { key: "Escape" });
  expect(onClose).toHaveBeenCalledTimes(1);
});

test("BinDetails supports preview, replace, and confirmed delete for editors", async () => {
  const calls: Array<{ url: string; method: string }> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url, init) => {
      const method = init?.method ?? "GET";
      calls.push({ url: String(url), method });
      if (String(url).endsWith("/documents/doc-1") && method === "DELETE") {
        return new Response(null, { status: 204 });
      }
      if (String(url).includes("/documents/doc-1/preview")) {
        return Response.json({
          id: "doc-1",
          bin_id: "bin-1",
          name: "architecture.txt",
          source_type: "upload",
          media_type: "text/plain",
          version: 1,
          change_note: null,
          uploaded_by: "owner-1234",
          created_at: "2026-11-01T10:00:00Z",
          updated_at: "2026-11-01T10:00:00Z",
          chunk_count: 1,
          status: "succeeded",
          last_error: null,
          highlighted_chunk_id: null,
          chunks: [{ chunk_id: "c1", chunk_index: 0, text: "System architecture overview." }],
          versions: [],
        });
      }
      return Response.json([
        {
          id: "doc-1",
          name: "architecture.txt",
          uploaded_by: "owner-1234",
          created_at: "2026-11-01T10:00:00Z",
          chunk_count: 1,
          version: 1,
          status: "succeeded",
          last_error: null,
        },
      ]);
    }),
  );

  render(
    <WorkspaceProvider>
      <BinDetails
        bin={{
          id: "bin-1",
          user_id: "owner-1234",
          title: "Engineering",
          vector_namespace: "ns-eng",
          can_edit: true,
          can_manage: true,
        }}
      />
    </WorkspaceProvider>,
  );

  await waitFor(() => expect(screen.getByText("architecture.txt")).toBeTruthy());
  expect(screen.getByText("v1")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "Preview" }));
  await waitFor(() => expect(screen.getByText("System architecture overview.")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Close source preview" }));

  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  expect(screen.getByRole("dialog")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Delete document" }));

  await waitFor(() =>
    expect(calls.some((call) => call.method === "DELETE" && call.url.endsWith("/documents/doc-1"))).toBe(true),
  );
});

test("CitationPanel triggers inspect callback when citation includes bin_id and item_id", () => {
  const onInspect = vi.fn();
  render(
    <CitationPanel
      citations={[
        {
          bin_title: "Engineering",
          item_name: "deploy.md",
          chunk_id: "c-1",
          chunk_excerpt: "Verify migrations before deploy.",
          bin_id: "bin-1",
          item_id: "doc-1",
          version: 2,
        },
      ]}
      onInspectCitation={onInspect}
    />,
  );

  fireEvent.click(screen.getByRole("button", { name: "Inspect source" }));
  expect(onInspect).toHaveBeenCalledWith(
    expect.objectContaining({ bin_id: "bin-1", item_id: "doc-1", chunk_id: "c-1" }),
  );
});
