import path from "node:path";
import { cloudflare } from "@cloudflare/vite-plugin";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [react(), tailwindcss(), cloudflare()],
  resolve: { alias: { "@": path.resolve(import.meta.dirname, "src") } },
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            // Clerk is loaded with the shell but changes far less often than app
            // code; keeping it in its own chunk improves caching and keeps the
            // main entry chunk under the size warning threshold.
            { name: "clerk", test: /[\\/]node_modules[\\/]@clerk[\\/]/, priority: 2 },
          ],
        },
      },
    },
  },
});
