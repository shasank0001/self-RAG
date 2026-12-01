import {
  createContext,
  useCallback,
  useContext,
  useLayoutEffect,
  useState,
  type PropsWithChildren,
  type Context,
} from "react";
import { useAuth } from "@clerk/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setApiWorkspace } from "@/lib/api/client";
import { useChatStore } from "@/store/chatStore";
import type { Workspace } from "@/types/workspace";

export type { Workspace };

type WorkspaceContextValue = {
  workspace: Workspace | null;
  preferredWorkspaceId: string | null;
  selectWorkspace: (value: Workspace | null) => void;
};

// Keep the context identity stable when Vite refreshes a route or provider module.
const WorkspaceContext: Context<WorkspaceContextValue | null> =
  import.meta.hot?.data?.workspaceContext ??
  createContext<WorkspaceContextValue | null>(null);
if (import.meta.hot?.data) import.meta.hot.data.workspaceContext = WorkspaceContext;

function storageKeyForUser(userId: string | null | undefined): string | null {
  return userId ? `selfrag:workspace:${userId}` : null;
}

function readPersistedWorkspaceId(userId: string | null | undefined): string | null {
  const key = storageKeyForUser(userId);
  if (!key || typeof window === "undefined") return null;
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function writePersistedWorkspaceId(userId: string | null | undefined, workspaceId: string | null): void {
  const key = storageKeyForUser(userId);
  if (!key || typeof window === "undefined") return;
  try {
    if (workspaceId) {
      window.sessionStorage.setItem(key, workspaceId);
    } else {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Ignore storage failures in restricted browser environments.
  }
}

export function useWorkspace() {
  const value = useContext(WorkspaceContext);
  if (!value) throw new Error("Workspace provider is missing");
  return value;
}

function QueryScope({ children }: PropsWithChildren) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: { queries: { refetchOnWindowFocus: true, retry: 1 } },
      }),
  );
  useLayoutEffect(
    () => () => {
      void client.cancelQueries();
      client.clear();
    },
    [client],
  );
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

function AccountScope({
  userId,
  children,
}: PropsWithChildren<{ userId: string | null | undefined }>) {
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [preferredWorkspaceId, setPreferredWorkspaceId] = useState<string | null>(() =>
    readPersistedWorkspaceId(userId),
  );
  const reset = () => {
    useChatStore.getState().resetStreamState();
    useChatStore.getState().setActiveSession(null);
  };
  useLayoutEffect(() => {
    setApiWorkspace(null);
    reset();
    return () => {
      setApiWorkspace(null);
      reset();
    };
  }, []);
  const selectWorkspace = useCallback(
    (value: Workspace | null) => {
      setApiWorkspace(value?.id ?? null);
      reset();
      setWorkspace(value);
      setPreferredWorkspaceId(value?.id ?? null);
      writePersistedWorkspaceId(userId, value?.id ?? null);
    },
    [userId],
  );
  return (
    <WorkspaceContext.Provider
      value={{ workspace, preferredWorkspaceId, selectWorkspace }}
    >
      <QueryScope key={workspace?.id ?? "personal"}>{children}</QueryScope>
    </WorkspaceContext.Provider>
  );
}

export function WorkspaceProvider({ children }: PropsWithChildren) {
  const { userId } = useAuth();
  return (
    <AccountScope key={userId ?? "signed-out"} userId={userId}>
      {children}
    </AccountScope>
  );
}
