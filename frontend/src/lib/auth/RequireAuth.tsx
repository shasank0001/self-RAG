import { type ReactNode } from "react";
import { useAuth } from "@clerk/react";
import { Navigate, useLocation } from "react-router-dom";
import { useLocalAuth } from "@/lib/auth/localAuth";
import { getAuthProvider, isBypassAuth } from "@/lib/config";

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

function LocalRequireAuth({ children }: RequireAuthProps) {
  const { isLoaded, isSignedIn } = useLocalAuth();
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
  if (isBypassAuth()) {
    return <>{children}</>;
  }

  if (getAuthProvider() === "clerk") {
    return <ClerkRequireAuth>{children}</ClerkRequireAuth>;
  }

  return <LocalRequireAuth>{children}</LocalRequireAuth>;
}
