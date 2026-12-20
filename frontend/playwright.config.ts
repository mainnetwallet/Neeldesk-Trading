import { defineConfig, devices } from '@playwright/test';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

/**
 * NEELDESK Playwright configuration.
 *
 * The suite never talks to the Python backend: `webServer` builds the SPA with
 * `VITE_MOCK_API=1` (see `src/api/mockFixtures.ts`) and serves the static bundle with
 * `vite preview`, so every API and WebSocket response is deterministic.
 *
 * Browser: the Playwright-bundled Chromium when installed; otherwise the system
 * Chromium is used. `channel` is deliberately avoided so either layout works on the
 * Debian/arm64 host.
 */

function bundledChromiumAvailable(): boolean {
  const root = process.env.PLAYWRIGHT_BROWSERS_PATH ?? path.join(os.homedir(), '.cache', 'ms-playwright');
  try {
    return fs.readdirSync(root).some((entry) => /^chromium/.test(entry));
  } catch {
    return false;
  }
}

function systemChromiumPath(): string | undefined {
  if (process.env.PW_CHROMIUM_EXECUTABLE) return process.env.PW_CHROMIUM_EXECUTABLE;
  for (const candidate of ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome']) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return undefined;
}

const useBundled = bundledChromiumAvailable() && !process.env.PW_USE_SYSTEM_CHROMIUM;
const executablePath = useBundled ? undefined : systemChromiumPath();

const PORT = Number(process.env.PW_PORT ?? 4173);
const BASE_URL = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: './tests/e2e',
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers: 1,
  reporter: [['list']],
  timeout: 90_000,
  expect: { timeout: 15_000 },
  outputDir: './test-results',
  use: {
    baseURL: BASE_URL,
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    deviceScaleFactor: 1,
    launchOptions: {
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--force-device-scale-factor=1'],
      ...(executablePath ? { executablePath } : {}),
    },
  },
  projects: [
    // The 1920x1080 project is the default; `desk-mobile.spec.ts` overrides the viewport
    // (and `isMobile`) per test via `test.use({...})`.
    {
      name: 'desktop-1920x1080',
      testMatch: /.*\.spec\.ts/,
      use: {
        ...devices['Desktop Chrome'],
        viewport: { width: 1920, height: 1080 },
        deviceScaleFactor: 1,
      },
    },
  ],
  webServer: {
    // `VAR=1 cmd` is POSIX-only (cmd.exe on Windows cannot parse it), so the mock flag is
    // passed through `env`, which Playwright applies on every platform.
    command: `npm run build:mock && npm run preview -- --port ${PORT} --host 127.0.0.1`,
    env: { VITE_MOCK_API: '1' },
    url: BASE_URL,
    reuseExistingServer: !process.env.CI,
    timeout: 240_000,
    stdout: 'ignore',
    stderr: 'pipe',
  },
});
