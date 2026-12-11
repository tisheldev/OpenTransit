import { defineConfig } from "@playwright/test";

// README media: screenshots and short screen recordings of the web test client for the
// repository's README (`npm run media:readme`). Not a test suite: nothing here is asserted
// beyond "the screen is there", and the normal e2e run (playwright.config.ts) never picks
// it up.
//
// It runs the dev server in fixtures mode (MSW answers /v1, so no API, Docker or
// credentials are needed) on the real OpenFreeMap basemap, so the map has streets. The
// browser opens a visible window by default: a real graphics card draws the map and its
// animations far more reliably than headless WebGL. Set HEADLESS=1 to hide it.
//
// Output: docs/media/readme/ (PNG screenshots, WebM recordings and a trim file per
// recording). See media/README.md.
const port = Number(process.env.OT_MEDIA_PORT ?? 5175);

export default defineConfig({
  testDir: "./media",
  fullyParallel: false,
  workers: 1,
  retries: 1,
  timeout: 180_000,
  reporter: "list",
  use: {
    baseURL: `http://localhost:${port}`,
    headless: process.env.HEADLESS === "1",
    locale: "he-IL",
    timezoneId: "Asia/Jerusalem",
  },
  webServer: {
    command: `npx vite --mode fixtures --port ${port} --strictPort`,
    url: `http://localhost:${port}`,
    reuseExistingServer: true,
    timeout: 120_000,
    env: { VITE_MAP_STYLE: "openfreemap" },
  },
});
