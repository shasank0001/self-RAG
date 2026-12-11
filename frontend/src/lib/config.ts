export type AuthProviderKind = "local" | "clerk";

function runtimeConfig() {
  if (typeof window === "undefined") {
    return undefined;
  }
  return window.__SELF_RAG_CONFIG__;
}

export function getApiBaseUrl(): string {
  const runtime = runtimeConfig();
  if (runtime && typeof runtime.API_BASE_URL === "string") {
    return runtime.API_BASE_URL;
  }
  return import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";
}

export function isBypassAuth(): boolean {
  const runtime = runtimeConfig();
  const raw =
    runtime && typeof runtime.BYPASS_AUTH === "string" && runtime.BYPASS_AUTH !== ""
      ? runtime.BYPASS_AUTH
      : import.meta.env.VITE_BYPASS_AUTH;
  return raw === "true";
}

export function getClerkPublishableKey(): string {
  const runtime = runtimeConfig();
  const raw =
    runtime && typeof runtime.CLERK_PUBLISHABLE_KEY === "string" && runtime.CLERK_PUBLISHABLE_KEY.trim() !== ""
      ? runtime.CLERK_PUBLISHABLE_KEY
      : import.meta.env.VITE_CLERK_PUBLISHABLE_KEY;
  return (raw ?? "").trim();
}

export function getAuthProvider(): AuthProviderKind {
  const runtime = runtimeConfig();
  const explicit = (
    (runtime && typeof runtime.AUTH_PROVIDER === "string" && runtime.AUTH_PROVIDER.trim() !== ""
      ? runtime.AUTH_PROVIDER
      : import.meta.env.VITE_AUTH_PROVIDER) ?? ""
  )
    .trim()
    .toLowerCase();

  if (explicit === "clerk") {
    return "clerk";
  }
  if (explicit === "local") {
    return "local";
  }
  return getClerkPublishableKey() ? "clerk" : "local";
}
