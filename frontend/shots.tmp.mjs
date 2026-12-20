import { chromium } from '@playwright/test';
import fs from 'node:fs';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const OUT = process.env.OUT_DIR ?? '/tmp/shots';
fs.mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });

async function shot(name, url, viewport, extra) {
  const ctx = await browser.newContext({ viewport, ...(extra ?? {}) });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/${url}`);
  await page.waitForTimeout(2600);
  await page.screenshot({ path: `${OUT}/${name}.png`, fullPage: Boolean(extra?.fullPage) });
  await ctx.close();
}

await shot('desk-1920x1080', '?mock=1&scenario=ok&live=1#/desk', { width: 1920, height: 1080 });
await shot('desk-stale', '?mock=1&scenario=stale#/desk', { width: 1920, height: 1080 });
await shot('desk-error', '?mock=1&scenario=error#/desk', { width: 1920, height: 1080 });
await shot('desk-empty', '?mock=1&scenario=empty#/desk', { width: 1920, height: 1080 });
await shot('mobile-390', '?mock=1&scenario=ok#/desk', { width: 390, height: 844 }, { isMobile: true, hasTouch: true, fullPage: true });

for (const route of ['scanner', 'meetings', 'journal', 'performance', 'playbook', 'backtest', 'settings']) {
  await shot(`page-${route}`, `?mock=1&scenario=ok#/${route}`, { width: 1920, height: 1080 });
}
await shot('page-meeting-detail', '?mock=1&scenario=ok#/meetings/mtg_20261220_1504_btcusdt', { width: 1920, height: 1080 });

// LIVE modal
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
  await page.waitForTimeout(2200);
  await page.click('[data-testid="toggle-live"]');
  await page.waitForTimeout(1200);
  await page.screenshot({ path: `${OUT}/live-confirm-modal.png` });
  await ctx.close();
}

await browser.close();
console.log('shots written to', OUT);