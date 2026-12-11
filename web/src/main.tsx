import { ClerkProvider } from "@clerk/react";
import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { ErrorBox, Spinner, ToastProvider } from "./components/ui";
import { initTheme } from "./lib/theme";
import "./index.css";

initTheme();

/** Clerk renders in its own tree; map it onto the dashboard's navy tokens so the sign-in card matches. */
const clerkAppearance = {
  variables: {
    colorPrimary: "var(--primary)",
    colorBackground: "var(--card)",
    colorInput: "var(--background)",
    colorForeground: "var(--foreground)",
    colorMutedForeground: "var(--muted-foreground)",
    colorNeutral: "var(--foreground)",
    colorInputForeground: "var(--foreground)",
    colorPrimaryForeground: "var(--primary-foreground)",
    colorDanger: "var(--destructive)",
    colorSuccess: "var(--success)",
    colorRing: "var(--ring)",
    borderRadius: "0.625rem",
    fontFamily: '"Plus Jakarta Sans", "Inter Variable", ui-sans-serif, system-ui, sans-serif',
  },
};

/** The publishable key comes from the Worker at runtime, so one build works for any Clerk instance. */
function Root() {
  const [key, setKey] = useState<string | null>(import.meta.env.VITE_CLERK_PUBLISHABLE_KEY ?? null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (key) return;
    fetch("/api/public-config")
      .then((r) => r.json() as Promise<{ clerkPublishableKey?: string }>)
      .then((c) => (c.clerkPublishableKey ? setKey(c.clerkPublishableKey) : setError("CLERK_PUBLISHABLE_KEY is not set on the Worker")))
      .catch(() => setError("Could not load dashboard config"));
  }, [key]);
  if (error) return <ErrorBox error={error} />;
  if (!key) return <Spinner label="Starting dashboard…" />;
  return (
    <ClerkProvider publishableKey={key} afterSignOutUrl="/" appearance={clerkAppearance}>
      <ToastProvider>
        <App />
      </ToastProvider>
    </ClerkProvider>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Root />
  </StrictMode>,
);
