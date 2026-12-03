import { type ReactNode } from "react";
import { useAuth } from "@clerk/react";
import { Navigate, useLocation } from "react-router-dom";

const bypassAuth = import.meta.env.VITE_BYPASS_AUTH === "true";

type RequireAuthProps = {
  children: ReactNode;
};

function ClerkRequireAuth({ children }: RequireAuthProps) {
  const { isLoaded, isSignedIn } = useAuth();
  const location = useLocation();

  if (!isLoaded) {
    return <section className="page-card">Loading authentication...</section>;
  }

  if (!isSignedIn) {
    const redirectTo = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to="/sign-in" replace state={{ redirectTo }} />;
  }

  return <>{children}</>;
}

export function RequireAuth({ children }: RequireAuthProps) {
  if (bypassAuth) {
    return <>{children}</>;
  }

  return <ClerkRequireAuth>{children}</ClerkRequireAuth>;
}
