import { SignIn, useAuth } from "@clerk/react";
import { Navigate, useLocation } from "react-router-dom";

const bypassAuth = import.meta.env.VITE_BYPASS_AUTH === "true";

function ClerkSignInPage() {
  const { isLoaded, isSignedIn } = useAuth();
  const location = useLocation();
  const redirectTo = (location.state as { redirectTo?: string } | null)?.redirectTo ?? "/";

  if (isLoaded && isSignedIn) {
    return <Navigate to={redirectTo} replace />;
  }

  return (
    <section className="auth-page">
      <SignIn routing="path" path="/sign-in" signUpUrl="/sign-up" forceRedirectUrl={redirectTo} />
    </section>
  );
}

export function SignInPage() {
  if (bypassAuth) {
    return (
      <section className="auth-page">
        <div className="page-card">
          <h2>Sign in</h2>
          <p>Authentication is bypassed in local screenshot mode.</p>
        </div>
      </section>
    );
  }

  return <ClerkSignInPage />;
}
