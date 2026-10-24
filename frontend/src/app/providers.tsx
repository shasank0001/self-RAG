import { type PropsWithChildren } from "react";
import { AuthProvider } from "@/lib/auth/provider";
import { WorkspaceProvider } from "@/lib/workspace/context";

export function AppProviders({ children }: PropsWithChildren) {
  return <AuthProvider><WorkspaceProvider>{children}</WorkspaceProvider></AuthProvider>;
}
