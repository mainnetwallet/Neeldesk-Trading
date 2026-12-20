import { chromium } from '@playwright/test';
import fs from 'node:fs';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const OUT = '/tmp/shots';
fs.mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });

// 1) Exact 1920x1080 density numbers
{
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
  await page.waitForTimeout(2600);
  const m = await page.evaluate(() => {
    const panels = Array.from(document.querySelectorAll('[data-testid^="panel-"]')).map((el) => {
      const r = el.getBoundingClientRect();
      return { id: el.getAttribute('data-testid'), state: el.getAttribute('data-state'), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), bottom: Math.round(r.bottom) };
    });
    return {
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
      bodyScrollHeight: document.body.scrollHeight,
      maxPanelBottom: Math.max(...panels.map((p) => p.bottom)),
      panels,
      canvases: document.querySelectorAll('canvas').length,
    };
  });
  console.log('DENSITY', JSON.stringify(m, null, 1));
  await page.screenshot({ path: `${OUT}/final-desk.png` });
  await ctx.close();
}

// 2) Remaining pages screenshots
for (const [name, url] of [
  ['final-scanner', '?mock=1&scenario=ok#/scanner'],
  ['final-meetings', '?mock=1&scenario=ok#/meetings'],
  ['final-meeting-detail', '?mock=1&scenario=ok#/meetings/mtg_20261220_1504_btcusdt'],
  ['final-journal', '?mock=1&scenario=ok#/journal'],
  ['final-performance', '?mock=1&scenario=ok#/performance'],
  ['final-playbook', '?mock=1&scenario=ok#/playbook'],
  ['final-backtest', '?mock=1&scenario=ok#/backtest'],
  ['final-settings', '?mock=1&scenario=ok#/settings'],
]) {
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();
  const errs = [];
  page.on('pageerror', (e) => errs.push(e.message));
  await page.goto(`${BASE}/${url}`);
  await page.waitForTimeout(2400);
  await page.screenshot({ path: `${OUT}/${name}.png` });
  if (errs.length) console.log('PAGE ERRORS on', name, errs);
  const canv = await page.evaluate(() => document.querySelectorAll('canvas').length);
  console.log(name, 'canvases:', canv);
  await ctx.close();
}

await browser.close();