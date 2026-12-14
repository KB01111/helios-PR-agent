/**
 * Test-only Clerk harness aliased ONLY by `vite.e2e.config.ts` during Playwright UI tests.
 *
 * SECURITY: Never imported by `web/src/**` or production builds (`vite.config.ts` / `wrangler deploy`).
 * Production authentication via Clerk + Cloudflare Worker remains 100% untouched.
 */
import type { ReactNode } from "react";

export function ClerkProvider({ children }: { children: ReactNode; publishableKey?: string; afterSignOutUrl?: string; appearance?: unknown }) {
  return <>{children}</>;
}

export function Show({ when, children }: { when: "signed-in" | "signed-out"; children: ReactNode }) {
  const mode = typeof window !== "undefined" ? (window as unknown as { __HELIOS_E2E_AUTH__?: string }).__HELIOS_E2E_AUTH__ : undefined;
  const signedOut = mode === "signed-out";
  if (when === "signed-out") return signedOut ? <>{children}</> : null;
  return signedOut ? null : <>{children}</>;
}

export function SignIn() {
  return <div data-testid="clerk-sign-in-stub">Sign in (Playwright test harness)</div>;
}

export function UserButton() {
  return (
    <button type="button" aria-label="Test user profile" className="rounded-full bg-primary/15 px-2 py-1 text-xs font-medium text-foreground">
      TU
    </button>
  );
}

export function useAuth() {
  return {
    isLoaded: true,
    isSignedIn: true,
    getToken: async () => "e2e-synthetic-jwt",
    userId: "user_e2e_helios",
    orgId: "org_e2e_helios",
  };
}

export function useUser() {
  return {
    isLoaded: true,
    isSignedIn: true,
    user: {
      id: "user_e2e_helios",
      fullName: "Helios E2E Reviewer",
      primaryEmailAddress: { emailAddress: "e2e@helios.local" },
    },
  };
}

export function useOrganization() {
  return {
    isLoaded: true,
    organization: {
      id: "org_e2e_helios",
      name: "Helios E2E Org",
      slug: "helios-e2e",
    },
    membership: { role: "org:admin" },
  };
}

export function OrganizationProfile() {
  return <div data-testid="clerk-org-profile-stub">Organization profile (Playwright test harness)</div>;
}

export function OrganizationSwitcher() {
  return <div data-testid="clerk-org-switcher-stub">Helios E2E Org</div>;
}
