import { defineConfig, devices } from '@playwright/test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

/**
 * NEELDESK Playwright configuration.
 *
 * The E2E suite never talks to the Python backend. `webServer` builds the SPA with
 * `VITE_MOCK_API=1` (see `src/api/mockFixtures.ts`) and serves the static bundle with
 * `vite preview`; every API and WebSocket call is then answered by the mock layer.
 *
 * Browser selection: prefer the Playwright-bundled Chromium (`npx playwright install
 * chromium`). On hosts where only a system Chromium exists, the executable is picked up
 * from PW_CHROMIUM_EXECUTABLE or /usr/bin/chromium.
 */

function resolveChromiumExecutable(): string | undefined {
  if (process.env.PW_CHROMIUM_EXECUTABLE) return process.env.PW_CHROMIUM_EXECUTABLE;
  const cacheRoots = [
    process.env.PLAYWRIGHT_BROWSERS_PATH,
    path.join(os.homedir(), '.cache', 'ms-playwright'),
  ].filter(Boolean) as string[];
  for (const root of cacheRoots) {
    try {
      const entries = fs.readdirSync(root);
      const chromium = entries.find((e) => /^chromium-\d+$/.test(e));
      if (chromium) {
        const candidate = path.join(root, chromium, 'chrome-linux', 'chrome');
        if (fs.existsSync(candidate)) return undefined; // bundled build works, use default
      }
    } catch {
      /* cache root missing */
    }
  }
  for (const candidate of ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome']) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return undefined;
}

const executablePath = resolveChromiumExecutable();

export default defineConfig({
  testDir: './tests/e2e',
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers: 1,
  reporter: [['list']],
  timeout: 60_000,
  expect: { timeout: 10_000 },
  outputDir: './test-results',
  use: {
    baseURL: 'http://127.0.0.1:4173',
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    // Deterministic viewport-independent behaviour for the density tests.
    deviceScaleFactor: 1,
    launchOptions: {
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--force-device-scale-factor=1'],
      ...(executablePath ? { executablePath } : {}),
    },
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'], viewport: { width: 1920, height: 1080 } },
    },
  ],
  webServer: {
    command: 'npm run build:mock && npm run preview',
    url: 'http://127.0.0.1:4173',
    reuseExistingServer: !process.env.CI,
    timeout: 240_000,
    stdout: 'ignore',
    stderr: 'pipe',
    env: { VITE_MOCK_API: '1' },
  },
});
