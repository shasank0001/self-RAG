import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router-dom";
import { ClerkProvider } from "@clerk/react";
import { AppProviders } from "./app/providers";
import { router } from "./routes";
import "./styles.css";

const clerkPublishableKey = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY;
const bypassAuth = import.meta.env.VITE_BYPASS_AUTH === "true";

if (!clerkPublishableKey && !bypassAuth) {
  throw new Error("Missing VITE_CLERK_PUBLISHABLE_KEY in frontend environment");
}

const appTree = (
  <AppProviders>
    <RouterProvider router={router} />
  </AppProviders>
);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {clerkPublishableKey ? (
      <ClerkProvider publishableKey={clerkPublishableKey}>{appTree}</ClerkProvider>
    ) : (
      appTree
    )}
  </StrictMode>,
);
