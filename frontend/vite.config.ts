import { configDefaults, defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

const api = process.env.VITE_API_PROXY ?? "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react()],
  // Libraries in their own files (ADR-055): they change only when a dependency is upgraded, so after an
  // app update the browser keeps them cached and downloads just the app's own code.
  // ADR-253: function names stay in the built files, so an error report says which component broke.
  esbuild: { keepNames: true },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return undefined;
          if (/node_modules\/(react|react-dom|react-router|react-router-dom|scheduler)\//.test(id)) return "react";
          if (/node_modules\/(antd|@ant-design|rc-[^/]+|@rc-component)\//.test(id)) return "antd";
          return undefined;  // other libraries go with the pages that use them
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: { "/api": { target: api, ws: true, changeOrigin: true } },
  },
  // e2e/ holds the Playwright browser tests (npm run e2e), not vitest tests.
  test: {
    environment: "jsdom", globals: true, testTimeout: 60_000, setupFiles: ["./src/setupTests.ts"],
    exclude: [...configDefaults.exclude, "e2e/**"],
    // ADR-192: antd and the other big libraries bundled once per run instead of thousands of CommonJS files
    // imported by every test file: "collect" went from ~280 s to ~35 s (summed over workers), a run from ~100 s
    // to ~30 s. Remove this line to go back to plain imports.
    deps: { optimizer: { web: { enabled: true, include: ["antd", "@ant-design/icons", "react", "react-dom", "react-router-dom", "@tanstack/react-query"] } } },
    // ADR-192: in CI (GitHub Actions sets CI, scripts/ci.sh sets CI=1) the machine is shared with the backend's
    // pytest and other jobs: 3 workers, not one per core, so jsdom tests do not starve each other.
    ...(process.env.CI ? { maxWorkers: 3, minWorkers: 1 } : {}),
  },
});
