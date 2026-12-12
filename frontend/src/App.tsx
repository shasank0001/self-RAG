import { Show, SignInButton, SignUpButton, UserButton } from "@clerk/react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";

import { ErrorBoundary } from "@/components/ErrorBoundary";
import { WorkspaceSwitcher } from "@/components/WorkspaceSwitcher";
import { useOptionalLocalAuth } from "@/lib/auth/localAuth";
import { getAuthProvider, isBypassAuth } from "@/lib/config";
import { useTheme } from "@/lib/theme";
import { useChatStore } from "@/store/chatStore";

const navItems = [
  { path: "/", label: "Bins" },
  { path: "/history", label: "History" },
  { path: "/settings", label: "Settings" },
];

function ClerkAuthControls() {
  return (
    <>
      <Show when="signed-out">
        <SignInButton />
        <SignUpButton />
      </Show>
      <Show when="signed-in">
        <UserButton />
      </Show>
    </>
  );
}

function LocalAuthControls() {
  const localAuth = useOptionalLocalAuth();
  const navigate = useNavigate();

  if (!localAuth || !localAuth.isSignedIn) {
    return (
      <>
        <Link to="/sign-in">Sign in</Link>
        <Link to="/sign-up">Sign up</Link>
      </>
    );
  }

  const handleLogout = () => {
    localAuth.logout();
    navigate("/sign-in", { replace: true });
  };

  return (
    <>
      {localAuth.user?.email ? (
        <span className="auth-user-email" title={localAuth.user.email}>
          {localAuth.user.email}
        </span>
      ) : null}
      <button type="button" className="auth-logout-button" onClick={handleLogout}>
        Sign out
      </button>
    </>
  );
}

function HeaderAuthControls() {
  if (isBypassAuth()) {
    return <span className="auth-badge">Preview mode</span>;
  }
  if (getAuthProvider() === "clerk") {
    return <ClerkAuthControls />;
  }
  return <LocalAuthControls />;
}

export default function App() {
  const { pathname } = useLocation();
  const isChatRoute = pathname.startsWith("/chat");
  const activeSessionId = useChatStore((state) => state.activeSessionId);
  const chatPath = activeSessionId ? `/chat/${activeSessionId}` : "/chat";
  const { theme, toggleTheme } = useTheme();

  return (
    <div className={isChatRoute ? "app-shell is-chat-route" : "app-shell"}>
      <header className="topbar">
        <h1>Self-RAG Atlas</h1>
        <WorkspaceSwitcher />
        <nav>
          {navItems.slice(0, 1).map((item) => (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) => (isActive ? "active" : "")}
              end={item.path === "/"}
            >
              {item.label}
            </NavLink>
          ))}
          <NavLink to={chatPath} className={({ isActive }) => (isActive || isChatRoute ? "active" : "")}>
            Chat
          </NavLink>
          {navItems.slice(1).map((item) => (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) => (isActive ? "active" : "")}
              end={item.path === "/"}
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
        <div className="auth-cta">
          <button
            type="button"
            className="theme-toggle-button"
            onClick={toggleTheme}
            aria-pressed={theme === "dark"}
            aria-label={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
            title={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
          >
            {theme === "dark" ? "Light" : "Dark"}
          </button>
          <HeaderAuthControls />
        </div>
      </header>
      <main className={isChatRoute ? "content is-chat-route" : "content"}>
        <ErrorBoundary key={pathname}>
          <Outlet />
        </ErrorBoundary>
      </main>
    </div>
  );
}
