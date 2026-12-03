import { useAuth } from "@clerk/react";
import { type PropsWithChildren, useLayoutEffect } from "react";
import { setTokenGetter } from "@/lib/auth/token";

const bypassAuth = import.meta.env.VITE_BYPASS_AUTH === "true";

function ClerkTokenBridge() {
  const { getToken } = useAuth();

  useLayoutEffect(() => {
    setTokenGetter(async () => getToken());
    return () => {
      setTokenGetter(null);
    };
  }, [getToken]);

  return null;
}

export function AuthProvider({ children }: PropsWithChildren) {
  return (
    <>
      {bypassAuth ? null : <ClerkTokenBridge />}
      {children}
    </>
  );
}
