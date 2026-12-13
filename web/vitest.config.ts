import { defineConfig } from "vitest/config";

// Worker unit tests run in Node (WebCrypto + fetch Request are built in).
export default defineConfig({ test: { include: ["worker/**/*.test.ts", "src/**/*.test.ts", "src/**/*.test.tsx"], environment: "node" } });
