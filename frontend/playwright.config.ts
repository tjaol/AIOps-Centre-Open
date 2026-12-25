import { defineConfig } from "@playwright/test";

// Browser end-to-end tests against a running platform (Mock agents).
// E2E_BASE_URL: the web UI (CI: http://127.0.0.1:8080 from docker compose; dev: http://127.0.0.1:5173).
// E2E_TOKEN: the ADMIN_TOKEN of that platform.
export default defineConfig({
  testDir: "e2e",
  timeout: 180_000,
  expect: { timeout: 15_000 },
  retries: 0,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://127.0.0.1:8080",
    locale: "zh-CN",
    trace: "off",
    screenshot: "only-on-failure",
  },
  outputDir: "e2e-results",
});
