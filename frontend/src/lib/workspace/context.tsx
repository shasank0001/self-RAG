import {
  createContext,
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

export type Workspace = {
  id: string;
  name: string;
  role: "owner" | "admin" | "editor" | "viewer";
};
type WorkspaceContextValue = {
  workspace: Workspace | null;
  selectWorkspace: (value: Workspace | null) => void;
};
// Keep the context identity stable when Vite refreshes a route or provider module.
const WorkspaceContext: Context<WorkspaceContextValue | null> =
  import.meta.hot?.data?.workspaceContext ??
  createContext<WorkspaceContextValue | null>(null);
if (import.meta.hot?.data) import.meta.hot.data.workspaceContext = WorkspaceContext;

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

function AccountScope({ children }: PropsWithChildren) {
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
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
  const selectWorkspace = (value: Workspace | null) => {
    setApiWorkspace(value?.id ?? null);
    reset();
    setWorkspace(value);
  };
  return (
    <WorkspaceContext.Provider value={{ workspace, selectWorkspace }}>
      <QueryScope key={workspace?.id ?? "personal"}>{children}</QueryScope>
    </WorkspaceContext.Provider>
  );
}

export function WorkspaceProvider({ children }: PropsWithChildren) {
  const { userId } = useAuth();
  return <AccountScope key={userId ?? "signed-out"}>{children}</AccountScope>;
}
