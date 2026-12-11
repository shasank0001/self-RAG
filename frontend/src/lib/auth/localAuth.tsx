import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type Context,
  type PropsWithChildren,
} from "react";

import { ApiError, getApiBaseUrl } from "@/lib/api/client";
import { setTokenGetter } from "@/lib/auth/token";

export type LocalAuthUser = {
  user_id: string;
  clerk_user_id: string;
  email: string | null;
  subject: string;
  auth_provider?: string;
};

type StoredSession = {
  token: string;
  user: LocalAuthUser;
};

type AuthTokenPayload = {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: LocalAuthUser;
};

export type LocalAuthContextValue = {
  isLoaded: boolean;
  isSignedIn: boolean;
  token: string | null;
  user: LocalAuthUser | null;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  logout: () => void;
};

const STORAGE_KEY = "selfrag:local-auth";

const LocalAuthContext: Context<LocalAuthContextValue | null> =
  import.meta.hot?.data?.localAuthContext ??
  createContext<LocalAuthContextValue | null>(null);
if (import.meta.hot?.data) import.meta.hot.data.localAuthContext = LocalAuthContext;

function readStoredSession(): StoredSession | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as Partial<StoredSession>;
    if (
      typeof parsed?.token === "string" &&
      parsed.token.trim() !== "" &&
      parsed.user &&
      typeof parsed.user.user_id === "string"
    ) {
      return { token: parsed.token, user: parsed.user };
    }
    return null;
  } catch {
    return null;
  }
}

function writeStoredSession(session: StoredSession | null): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    if (session) {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
    } else {
      window.localStorage.removeItem(STORAGE_KEY);
    }
  } catch {
    // Ignore storage failures in restricted browser environments.
  }
}

async function postLocalAuth(
  path: string,
  email: string,
  password: string,
): Promise<AuthTokenPayload> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });

  if (!response.ok) {
    try {
      const body = (await response.json()) as {
        error?: { message?: string; code?: string; details?: Record<string, unknown> };
      };
      throw new ApiError(body.error?.message ?? `Request failed (${response.status})`, {
        status: response.status,
        code: body.error?.code,
        details: body.error?.details,
      });
    } catch (err) {
      if (err instanceof ApiError) {
        throw err;
      }
      throw new ApiError(`Request failed (${response.status}). Please try again.`, {
        status: response.status,
      });
    }
  }

  return (await response.json()) as AuthTokenPayload;
}

export function LocalAuthProvider({ children }: PropsWithChildren) {
  const initialSession = useMemo(() => readStoredSession(), []);
  const [session, setSession] = useState<StoredSession | null>(initialSession);
  const [isLoaded, setIsLoaded] = useState<boolean>(() => initialSession === null);
  const tokenRef = useRef<string | null>(initialSession?.token ?? null);

  tokenRef.current = session?.token ?? null;

  useLayoutEffect(() => {
    setTokenGetter(async () => tokenRef.current);
    return () => {
      setTokenGetter(null);
    };
  }, []);

  useEffect(() => {
    if (!initialSession) {
      return;
    }
    const controller = new AbortController();
    fetch(`${getApiBaseUrl()}/api/v1/auth/me`, {
      headers: { Authorization: `Bearer ${initialSession.token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 401 || response.status === 403) {
          writeStoredSession(null);
          tokenRef.current = null;
          setSession(null);
          return;
        }
        if (response.ok) {
          const user = (await response.json()) as LocalAuthUser;
          const updated: StoredSession = { token: initialSession.token, user };
          writeStoredSession(updated);
          setSession(updated);
        }
      })
      .catch(() => {
        // Keep hydrated session if verification failed due to transient network error.
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setIsLoaded(true);
        }
      });

    return () => {
      controller.abort();
    };
  }, [initialSession]);

  const applyAuthPayload = useCallback((payload: AuthTokenPayload) => {
    const next: StoredSession = {
      token: payload.access_token,
      user: payload.user,
    };
    tokenRef.current = next.token;
    writeStoredSession(next);
    setSession(next);
    setIsLoaded(true);
  }, []);

  const login = useCallback(
    async (email: string, password: string) => {
      const payload = await postLocalAuth("/api/v1/auth/login", email, password);
      applyAuthPayload(payload);
    },
    [applyAuthPayload],
  );

  const register = useCallback(
    async (email: string, password: string) => {
      const payload = await postLocalAuth("/api/v1/auth/register", email, password);
      applyAuthPayload(payload);
    },
    [applyAuthPayload],
  );

  const logout = useCallback(() => {
    tokenRef.current = null;
    writeStoredSession(null);
    setSession(null);
    setIsLoaded(true);
  }, []);

  const value = useMemo<LocalAuthContextValue>(
    () => ({
      isLoaded,
      isSignedIn: Boolean(session?.token),
      token: session?.token ?? null,
      user: session?.user ?? null,
      login,
      register,
      logout,
    }),
    [isLoaded, session, login, register, logout],
  );

  return <LocalAuthContext.Provider value={value}>{children}</LocalAuthContext.Provider>;
}

export function useOptionalLocalAuth(): LocalAuthContextValue | null {
  return useContext(LocalAuthContext);
}

export function useLocalAuth(): LocalAuthContextValue {
  const ctx = useContext(LocalAuthContext);
  if (!ctx) {
    throw new Error("LocalAuthProvider is missing");
  }
  return ctx;
}
