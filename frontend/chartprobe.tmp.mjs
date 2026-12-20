import { chromium } from '@playwright/test';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
const page = await ctx.newPage();
page.on('console', (m) => {
  if (m.type() === 'error' || m.type() === 'warning') console.log('CONSOLE', m.type(), m.text().slice(0, 300));
});
page.on('pageerror', (e) => console.log('PAGEERROR', e.message));
await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
await page.waitForTimeout(3000);

const info = await page.evaluate(() => {
  const canvasHost = document.querySelector('[data-testid="chart-canvas"]');
  const canvases = Array.from(document.querySelectorAll('canvas'));
  const chartPanel = document.querySelector('[data-testid="panel-chart"]');
  return {
    chartHost: canvasHost ? { w: canvasHost.clientWidth, h: canvasHost.clientHeight, rect: canvasHost.getBoundingClientRect().toJSON() } : null,
    chartPanel: chartPanel ? { h: chartPanel.clientHeight } : null,
    canvasCount: canvases.length,
    canvases: canvases.slice(0, 4).map((c) => ({ w: c.width, h: c.height, cssW: c.clientWidth, cssH: c.clientHeight })),
    svgs: document.querySelectorAll('[data-testid="panel-chart"] svg').length,
  };
});
console.log(JSON.stringify(info, null, 2));
await browser.close();