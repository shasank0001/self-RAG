import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import App from "@/App";
import { AppProviders } from "@/app/providers";
import { apiFetch } from "@/lib/api/client";
import { RequireAuth } from "@/lib/auth/RequireAuth";
import { SignInPage } from "@/pages/SignInPage";
import { SignUpPage } from "@/pages/SignUpPage";

function resetRuntimeConfig() {
  delete window.__SELF_RAG_CONFIG__;
  window.localStorage.clear();
  window.sessionStorage.clear();
}

beforeEach(() => {
  resetRuntimeConfig();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetRuntimeConfig();
});

test("App renders cleanly without ClerkProvider when BYPASS_AUTH=true", async () => {
  window.__SELF_RAG_CONFIG__ = {
    API_BASE_URL: "http://localhost:8000",
    BYPASS_AUTH: "true",
    AUTH_PROVIDER: "local",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json([])),
  );

  render(
    <AppProviders>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route
            path="/"
            element={
              <RequireAuth>
                <App />
              </RequireAuth>
            }
          >
            <Route index element={<div>Bypass Home Content</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </AppProviders>,
  );

  expect(screen.getByText("Self-RAG Atlas")).toBeTruthy();
  expect(screen.getByText("Preview mode")).toBeTruthy();
  expect(screen.getByText("Bypass Home Content")).toBeTruthy();
});

test("Local auth sign-up, token injection, protected route, and sign-out work without ClerkProvider", async () => {
  window.__SELF_RAG_CONFIG__ = {
    API_BASE_URL: "http://localhost:8000",
    AUTH_PROVIDER: "local",
    BYPASS_AUTH: "false",
  };

  const authHeaders: Array<string | undefined> = [];

  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const pathname = new URL(url).pathname;
    const method = (init?.method ?? "GET").toUpperCase();
    const headers = (init?.headers ?? {}) as Record<string, string>;
    authHeaders.push(headers.Authorization);

    if (pathname === "/api/v1/auth/register" && method === "POST") {
      const body = JSON.parse(String(init?.body ?? "{}")) as { email: string; password: string };
      return Response.json(
        {
          access_token: "local-jwt-token-abc",
          token_type: "bearer",
          expires_in: 604800,
          user: {
            user_id: "user-local-1",
            clerk_user_id: "local:user-local-1",
            email: body.email,
            subject: "local:user-local-1",
            auth_provider: "local",
          },
        },
        { status: 201 },
      );
    }

    if (pathname === "/api/v1/workspaces") {
      return Response.json([]);
    }

    if (pathname === "/api/v1/bins") {
      return Response.json([]);
    }

    return Response.json({});
  });
  vi.stubGlobal("fetch", fetchMock);

  render(
    <AppProviders>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/sign-in/*" element={<SignInPage />} />
          <Route path="/sign-up/*" element={<SignUpPage />} />
          <Route
            path="/"
            element={
              <RequireAuth>
                <App />
              </RequireAuth>
            }
          >
            <Route index element={<div>Protected Bins View</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </AppProviders>,
  );

  // Unauthenticated visit to "/" redirects to local Sign in page.
  await waitFor(() => expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy());

  // Navigate to Sign up and create an account.
  fireEvent.click(screen.getByRole("link", { name: "Create one" }));
  await waitFor(() => expect(screen.getByRole("heading", { name: "Create account" })).toBeTruthy());

  fireEvent.change(screen.getByLabelText("Email"), { target: { value: "alice@example.com" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "strong-password-123" } });
  fireEvent.change(screen.getByLabelText("Confirm password"), {
    target: { value: "strong-password-123" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create account" }));

  // Redirects into protected App shell showing user email & Sign out button.
  await waitFor(() => expect(screen.getByText("Protected Bins View")).toBeTruthy());
  expect(screen.getByText("alice@example.com")).toBeTruthy();

  // Subsequent API requests carry the local Bearer JWT automatically.
  await apiFetch("/api/v1/bins");
  expect(authHeaders).toContain("Bearer local-jwt-token-abc");

  // Signing out clears token and returns to Sign in.
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(screen.getByRole("heading", { name: "Sign in" })).toBeTruthy());
  expect(window.localStorage.getItem("selfrag:local-auth")).toBeNull();
});

test("Local sign-in surfaces backend error on invalid credentials and succeeds on retry", async () => {
  window.__SELF_RAG_CONFIG__ = {
    API_BASE_URL: "http://localhost:8000",
    AUTH_PROVIDER: "local",
    BYPASS_AUTH: "false",
  };

  let attempt = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const pathname = new URL(url).pathname;
      if (pathname === "/api/v1/auth/login") {
        attempt += 1;
        if (attempt === 1) {
          return Response.json(
            { error: { code: "invalid_credentials", message: "Invalid email or password." } },
            { status: 401 },
          );
        }
        const body = JSON.parse(String(init?.body ?? "{}")) as { email: string };
        return Response.json({
          access_token: "local-jwt-token-login",
          token_type: "bearer",
          expires_in: 604800,
          user: {
            user_id: "user-local-2",
            clerk_user_id: "local:user-local-2",
            email: body.email,
            subject: "local:user-local-2",
            auth_provider: "local",
          },
        });
      }
      return Response.json([]);
    }),
  );

  render(
    <AppProviders>
      <MemoryRouter initialEntries={["/sign-in"]}>
        <Routes>
          <Route path="/sign-in/*" element={<SignInPage />} />
          <Route
            path="/"
            element={
              <RequireAuth>
                <App />
              </RequireAuth>
            }
          >
            <Route index element={<div>Signed In Workspace</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </AppProviders>,
  );

  fireEvent.change(screen.getByLabelText("Email"), { target: { value: "bob@example.com" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "wrong-pass" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

  await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Invalid email or password."));

  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "correct-pass" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

  await waitFor(() => expect(screen.getByText("Signed In Workspace")).toBeTruthy());
  expect(screen.getByText("bob@example.com")).toBeTruthy();
});
