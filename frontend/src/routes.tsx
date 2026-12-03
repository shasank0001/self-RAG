import { createBrowserRouter, Link, useRouteError } from "react-router-dom";

import App from "./App";
import { RequireAuth } from "./lib/auth/RequireAuth";
import { BinListPage } from "./pages/BinListPage";
import { ChatPage } from "./pages/ChatPage";
import { HistoryPage } from "./pages/HistoryPage";
import { InvitePage } from "./pages/InvitePage";
import { SettingsPage } from "./pages/SettingsPage";
import { SignInPage } from "./pages/SignInPage";
import { SignUpPage } from "./pages/SignUpPage";

function NotFoundPage() {
  return (
    <section className="page-card error-boundary-card" role="alert">
      <h2>Page not found</h2>
      <p className="bins-subtitle">The page you requested does not exist or has moved.</p>
      <div className="company-row-actions">
        <Link to="/" className="bins-primary-button">
          Back to Bins
        </Link>
      </div>
    </section>
  );
}

function RouteErrorPage() {
  const err = useRouteError();
  const message =
    err instanceof Error
      ? err.message
      : typeof err === "object" && err !== null && "statusText" in err
        ? String((err as { statusText?: unknown }).statusText ?? "Unexpected routing error")
        : "An unexpected error occurred while loading this page.";
  return (
    <section className="page-card error-boundary-card" role="alert">
      <h2>Something went wrong</h2>
      <p className="bins-subtitle">{message}</p>
      <div className="company-row-actions">
        <Link to="/" className="bins-primary-button">
          Back to Bins
        </Link>
      </div>
    </section>
  );
}

export const router = createBrowserRouter([
  {
    path: "/sign-in/*",
    element: <SignInPage />,
    errorElement: <RouteErrorPage />,
  },
  {
    path: "/sign-up/*",
    element: <SignUpPage />,
    errorElement: <RouteErrorPage />,
  },
  {
    path: "/",
    element: (
      <RequireAuth>
        <App />
      </RequireAuth>
    ),
    errorElement: <RouteErrorPage />,
    children: [
      { index: true, element: <BinListPage /> },
      { path: "chat", element: <ChatPage /> },
      { path: "chat/:sessionId", element: <ChatPage /> },
      { path: "history", element: <HistoryPage /> },
      { path: "history/:sessionId", element: <HistoryPage /> },
      { path: "settings", element: <SettingsPage /> },
      { path: "invite", element: <InvitePage /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
]);
