import { useState, type FormEvent } from "react";
import { SignIn, useAuth } from "@clerk/react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";

import { useLocalAuth } from "@/lib/auth/localAuth";
import { getAuthProvider, isBypassAuth } from "@/lib/config";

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

function LocalSignInPage() {
  const { isLoaded, isSignedIn, login } = useLocalAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const redirectTo = (location.state as { redirectTo?: string } | null)?.redirectTo ?? "/";

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (isLoaded && isSignedIn) {
    return <Navigate to={redirectTo} replace />;
  }

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await login(email.trim(), password);
      navigate(redirectTo, { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not sign in. Please try again.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="auth-page">
      <div className="page-card auth-card">
        <header className="auth-card-header">
          <h1>Self-RAG Atlas</h1>
          <h2>Sign in</h2>
          <p className="bins-subtitle">Sign in to access your knowledge bins and chat history.</p>
        </header>
        {error ? (
          <p className="bins-inline-error" role="alert">
            {error}
          </p>
        ) : null}
        <form className="auth-form" onSubmit={onSubmit}>
          <label>
            Email
            <input
              type="email"
              name="email"
              autoComplete="email"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              placeholder="you@example.com"
            />
          </label>
          <label>
            Password
            <input
              type="password"
              name="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="••••••••"
            />
          </label>
          <button type="submit" className="bins-primary-button" disabled={submitting}>
            {submitting ? "Signing in…" : "Sign in"}
          </button>
        </form>
        <p className="auth-footer">
          Don&apos;t have an account?{" "}
          <Link to="/sign-up" state={{ redirectTo }}>
            Create one
          </Link>
        </p>
      </div>
    </section>
  );
}

export function SignInPage() {
  if (isBypassAuth()) {
    return (
      <section className="auth-page">
        <div className="page-card auth-card">
          <h2>Sign in</h2>
          <p>Authentication is bypassed in local preview mode.</p>
          <Link to="/" className="bins-primary-button">
            Continue to Bins
          </Link>
        </div>
      </section>
    );
  }

  if (getAuthProvider() === "clerk") {
    return <ClerkSignInPage />;
  }

  return <LocalSignInPage />;
}
