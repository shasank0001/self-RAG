import { useAuth } from "@clerk/react";
import { type PropsWithChildren, useLayoutEffect } from "react";
import { LocalAuthProvider } from "@/lib/auth/localAuth";
import { setTokenGetter } from "@/lib/auth/token";
import { getAuthProvider, isBypassAuth } from "@/lib/config";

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
  if (isBypassAuth()) {
    return <>{children}</>;
  }

  if (getAuthProvider() === "clerk") {
    return (
      <>
        <ClerkTokenBridge />
        {children}
      </>
    );
  }

  return <LocalAuthProvider>{children}</LocalAuthProvider>;
}
