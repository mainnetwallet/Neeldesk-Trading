import { chromium } from '@playwright/test';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const OUT = process.env.OUT_DIR ?? '/tmp/shots';
import fs from 'node:fs';
fs.mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });

// Desktop desk (LIVE on, to show the banner)
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok&live=1#/desk`);
  await page.waitForTimeout(2500);
  await page.screenshot({ path: `${OUT}/desk-1920x1080.png` });
  const m = await page.evaluate(() => ({
    scrollHeight: document.documentElement.scrollHeight,
    innerHeight: window.innerHeight,
    bodyScroll: document.body.scrollHeight,
    panels: Array.from(document.querySelectorAll('[data-testid^="panel-"]')).map((el) => {
      const r = el.getBoundingClientRect();
      return { id: el.getAttribute('data-testid'), state: el.getAttribute('data-state'), y: Math.round(r.y), h: Math.round(r.height), w: Math.round(r.width), x: Math.round(r.x) };
    }),
  }));
  console.log('DESKTOP', JSON.stringify(m, null, 1));
  await page.screenshot({ path: `${OUT}/desk-stale.png` });
  await ctx.close();
}

// Stale desk
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=stale#/desk`);
  await page.waitForTimeout(2500);
  await page.screenshot({ path: `${OUT}/desk-stale-only.png` });
  await ctx.close();
}

// Mobile
{
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
  await page.waitForTimeout(2500);
  await page.screenshot({ path: `${OUT}/mobile-390.png`, fullPage: true });
  const m = await page.evaluate(() => ({ scrollHeight: document.documentElement.scrollHeight, scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth, innerHeight: window.innerHeight }));
  console.log('MOBILE', JSON.stringify(m));
  await ctx.close();
}

// LIVE modal
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
  await page.waitForTimeout(2000);
  await page.click('[data-testid="toggle-live"]');
  await page.waitForTimeout(1200);
  await page.screenshot({ path: `${OUT}/live-confirm-modal.png` });
  await ctx.close();
}

// Other pages
for (const route of ['scanner', 'meetings', 'journal', 'performance', 'playbook', 'backtest', 'settings']) {
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/${route}`);
  await page.waitForTimeout(2200);
  await page.screenshot({ path: `${OUT}/page-${route}.png` });
  await ctx.close();
}

// Meetings detail
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/meetings/mtg_20261220_1504_btcusdt`);
  await page.waitForTimeout(2200);
  await page.screenshot({ path: `${OUT}/page-meeting-detail.png` });
  await ctx.close();
}

await browser.close();
console.log('shots written to', OUT);