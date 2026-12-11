import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router-dom";
import { ClerkProvider } from "@clerk/react";
import { AppProviders } from "./app/providers";
import { getAuthProvider, getClerkPublishableKey, isBypassAuth } from "./lib/config";
import { router } from "./routes";
import "./styles.css";

const authProvider = getAuthProvider();
const clerkPublishableKey = getClerkPublishableKey();
const bypassAuth = isBypassAuth();

if (authProvider === "clerk" && !clerkPublishableKey && !bypassAuth) {
  throw new Error(
    "Missing VITE_CLERK_PUBLISHABLE_KEY in frontend environment while VITE_AUTH_PROVIDER=clerk",
  );
}

const appTree = (
  <AppProviders>
    <RouterProvider router={router} />
  </AppProviders>
);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {authProvider === "clerk" && clerkPublishableKey && !bypassAuth ? (
      <ClerkProvider publishableKey={clerkPublishableKey}>{appTree}</ClerkProvider>
    ) : (
      appTree
    )}
  </StrictMode>,
);
