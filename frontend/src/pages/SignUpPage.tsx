import { useState, type FormEvent } from "react";
import { SignUp, useAuth } from "@clerk/react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";

import { useLocalAuth } from "@/lib/auth/localAuth";
import { getAuthProvider, isBypassAuth } from "@/lib/config";

function ClerkSignUpPage() {
  const { isLoaded, isSignedIn } = useAuth();
  const location = useLocation();
  const redirectTo = (location.state as { redirectTo?: string } | null)?.redirectTo ?? "/";

  if (isLoaded && isSignedIn) {
    return <Navigate to={redirectTo} replace />;
  }

  return (
    <section className="auth-page">
      <SignUp routing="path" path="/sign-up" signInUrl="/sign-in" forceRedirectUrl={redirectTo} />
    </section>
  );
}

function LocalSignUpPage() {
  const { isLoaded, isSignedIn, register } = useLocalAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const redirectTo = (location.state as { redirectTo?: string } | null)?.redirectTo ?? "/";

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (isLoaded && isSignedIn) {
    return <Navigate to={redirectTo} replace />;
  }

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    if (password.length < 8) {
      setError("Password must be at least 8 characters long.");
      return;
    }
    if (password !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }
    setSubmitting(true);
    try {
      await register(email.trim(), password);
      navigate(redirectTo, { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not create account. Please try again.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="auth-page">
      <div className="page-card auth-card">
        <header className="auth-card-header">
          <h1>Self-RAG Atlas</h1>
          <h2>Create account</h2>
          <p className="bins-subtitle">Create a local account to start organizing your knowledge bins.</p>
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
              autoComplete="new-password"
              minLength={8}
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="At least 8 characters"
            />
          </label>
          <label>
            Confirm password
            <input
              type="password"
              name="confirmPassword"
              autoComplete="new-password"
              minLength={8}
              required
              value={confirmPassword}
              onChange={(event) => setConfirmPassword(event.target.value)}
              placeholder="Repeat password"
            />
          </label>
          <button type="submit" className="bins-primary-button" disabled={submitting}>
            {submitting ? "Creating account…" : "Create account"}
          </button>
        </form>
        <p className="auth-footer">
          Already have an account?{" "}
          <Link to="/sign-in" state={{ redirectTo }}>
            Sign in
          </Link>
        </p>
      </div>
    </section>
  );
}

export function SignUpPage() {
  if (isBypassAuth()) {
    return (
      <section className="auth-page">
        <div className="page-card auth-card">
          <h2>Sign up</h2>
          <p>Authentication is bypassed in local preview mode.</p>
          <Link to="/" className="bins-primary-button">
            Continue to Bins
          </Link>
        </div>
      </section>
    );
  }

  if (getAuthProvider() === "clerk") {
    return <ClerkSignUpPage />;
  }

  return <LocalSignUpPage />;
}
