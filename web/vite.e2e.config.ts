/**
 * Playwright-only Vite config for dogfooding the real Helios web dashboard SPA.
 *
 * Aliases `@clerk/react` to the test-only harness (`e2e/clerk-test-harness.tsx`)
 * and omits the Cloudflare Worker runtime plugin so Playwright serves the real
 * React app and intercepts `/api/*` deterministically with synthetic fixtures.
 * Never used in production builds (`vite.config.ts`).
 */
import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "src"),
      "@clerk/react": path.resolve(import.meta.dirname, "e2e/clerk-test-harness.tsx"),
    },
  },
  define: {
    "import.meta.env.VITE_CLERK_PUBLISHABLE_KEY": JSON.stringify("pk_test_helios_e2e_synthetic"),
  },
  server: {
    host: "127.0.0.1",
    port: 4173,
    strictPort: true,
  },
});
