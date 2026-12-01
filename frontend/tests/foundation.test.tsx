import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { MessageContent } from "@/components/MessageContent";
import { useHistoryList } from "@/hooks/useSessions";
import { ApiError, apiFetch } from "@/lib/api/client";

vi.mock("@/lib/auth/token", () => ({ getToken: async () => null }));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("ApiError preserves HTTP status, backend code, and details", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            error: {
              code: "conflict",
              message: "Access changed",
              details: { field: "visibility" },
            },
          }),
          { status: 409 },
        ),
    ),
  );

  try {
    await apiFetch("/api/v1/bins/1/access", { method: "PUT", body: {} });
    throw new Error("Expected ApiError");
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError);
    const apiError = error as ApiError;
    expect(apiError.status).toBe(409);
    expect(apiError.code).toBe("conflict");
    expect(apiError.message).toBe("Access changed");
    expect(apiError.details).toEqual({ field: "visibility" });
  }
});

test("MessageContent renders GFM tables, headings, blockquotes, and safe links", () => {
  render(
    <MessageContent
      content={[
        "## Summary",
        "",
        "> Grounded quote",
        "",
        "| Metric | Score |",
        "| --- | --- |",
        "| Recall | 0.92 |",
        "",
        "See [Docs](https://example.com/docs).",
      ].join("\n")}
    />,
  );

  expect(screen.getByRole("heading", { level: 2, name: "Summary" })).toBeTruthy();
  expect(screen.getByText("Grounded quote")).toBeTruthy();
  expect(screen.getByRole("table")).toBeTruthy();
  expect(screen.getByText("0.92")).toBeTruthy();
  const link = screen.getByRole("link", { name: "Docs" });
  expect(link.getAttribute("target")).toBe("_blank");
});

test("ConfirmDialog handles confirm, cancel, and Escape key", () => {
  const onConfirm = vi.fn();
  const onCancel = vi.fn();
  render(
    <ConfirmDialog
      open
      title="Delete group?"
      description="Grants will be removed."
      confirmLabel="Delete group"
      destructive
      onConfirm={onConfirm}
      onCancel={onCancel}
    />,
  );

  expect(screen.getByRole("dialog")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Delete group" }));
  expect(onConfirm).toHaveBeenCalledTimes(1);

  fireEvent.keyDown(window, { key: "Escape" });
  expect(onCancel).toHaveBeenCalledTimes(1);
});

test("ErrorBoundary catches child errors and allows retry", () => {
  const spy = vi.spyOn(console, "error").mockImplementation(() => undefined);
  let shouldThrow = true;

  function FlakyChild() {
    if (shouldThrow) throw new Error("Boom");
    return <p>Recovered</p>;
  }

  render(
    <ErrorBoundary>
      <FlakyChild />
    </ErrorBoundary>,
  );

  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.getByText("Boom")).toBeTruthy();
  shouldThrow = false;
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(screen.getByText("Recovered")).toBeTruthy();
  spy.mockRestore();
});

test("useHistoryList avoids N+1 message fetches and uses real timestamps", async () => {
  const fetchMock = vi.fn(async () =>
    Response.json([
      {
        id: "s-1",
        user_id: "u-1",
        title: "Architecture review",
        initial_bin_ids: [],
        last_active_bin_ids: [],
        created_at: "2026-11-01T10:00:00Z",
        updated_at: "2026-11-01T12:30:00Z",
      },
    ]),
  );
  vi.stubGlobal("fetch", fetchMock);

  function HistoryProbe() {
    const { items } = useHistoryList();
    return (
      <ul>
        {items.map((item) => (
          <li key={item.id}>
            {item.title}:{item.lastMessageAt}
          </li>
        ))}
      </ul>
    );
  }

  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <HistoryProbe />
    </QueryClientProvider>,
  );

  await waitFor(() =>
    expect(screen.getByText("Architecture review:2026-11-01T12:30:00Z")).toBeTruthy(),
  );
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
