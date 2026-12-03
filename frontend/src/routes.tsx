import { lazy, Suspense, type ReactNode } from "react";
import { createBrowserRouter, Link, useRouteError } from "react-router-dom";

import App from "./App";
import { RequireAuth } from "./lib/auth/RequireAuth";

const BinListPage = lazy(() =>
  import("./pages/BinListPage").then((m) => ({ default: m.BinListPage })),
);
const ChatPage = lazy(() =>
  import("./pages/ChatPage").then((m) => ({ default: m.ChatPage })),
);
const HistoryPage = lazy(() =>
  import("./pages/HistoryPage").then((m) => ({ default: m.HistoryPage })),
);
const InvitePage = lazy(() =>
  import("./pages/InvitePage").then((m) => ({ default: m.InvitePage })),
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);
const SignInPage = lazy(() =>
  import("./pages/SignInPage").then((m) => ({ default: m.SignInPage })),
);
const SignUpPage = lazy(() =>
  import("./pages/SignUpPage").then((m) => ({ default: m.SignUpPage })),
);

function RouteSuspense({ children }: { children: ReactNode }) {
  return (
    <Suspense
      fallback={
        <section className="page-card route-loading-skeleton" aria-busy="true">
          <div className="skeleton-bar skeleton-title" />
          <div className="skeleton-bar skeleton-line" />
          <div className="skeleton-bar skeleton-line short" />
        </section>
      }
    >
      {children}
    </Suspense>
  );
}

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
    element: (
      <RouteSuspense>
        <SignInPage />
      </RouteSuspense>
    ),
    errorElement: <RouteErrorPage />,
  },
  {
    path: "/sign-up/*",
    element: (
      <RouteSuspense>
        <SignUpPage />
      </RouteSuspense>
    ),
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
      {
        index: true,
        element: (
          <RouteSuspense>
            <BinListPage />
          </RouteSuspense>
        ),
      },
      {
        path: "chat",
        element: (
          <RouteSuspense>
            <ChatPage />
          </RouteSuspense>
        ),
      },
      {
        path: "chat/:sessionId",
        element: (
          <RouteSuspense>
            <ChatPage />
          </RouteSuspense>
        ),
      },
      {
        path: "history",
        element: (
          <RouteSuspense>
            <HistoryPage />
          </RouteSuspense>
        ),
      },
      {
        path: "history/:sessionId",
        element: (
          <RouteSuspense>
            <HistoryPage />
          </RouteSuspense>
        ),
      },
      {
        path: "settings",
        element: (
          <RouteSuspense>
            <SettingsPage />
          </RouteSuspense>
        ),
      },
      {
        path: "invite",
        element: (
          <RouteSuspense>
            <InvitePage />
          </RouteSuspense>
        ),
      },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
]);
