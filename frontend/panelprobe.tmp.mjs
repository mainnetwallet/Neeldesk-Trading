import { chromium } from '@playwright/test';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
const page = await ctx.newPage();
await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
await page.waitForTimeout(3000);

const info = await page.evaluate(() => {
  const out = {};
  for (const id of ['panel-positions', 'panel-matrix', 'panel-session', 'panel-exec', 'panel-depth', 'panel-tape', 'panel-chart']) {
    const panel = document.querySelector(`[data-testid="${id}"]`);
    if (!panel) continue;
    const overflowing = Array.from(panel.querySelectorAll('*'))
      .filter((el) => el.scrollWidth > el.clientWidth + 2 && el.clientWidth > 0)
      .slice(0, 3)
      .map((el) => ({ tag: el.tagName, cls: String(el.className).slice(0, 46), sw: el.scrollWidth, cw: el.clientWidth }));
    out[id] = { w: panel.clientWidth, h: panel.clientHeight, overflowing };
  }
  const eq = document.querySelector('[data-testid="session-equity-chart"]');
  out.sessionChart = eq ? { w: eq.clientWidth, h: eq.clientHeight, canvases: eq.querySelectorAll('canvas').length } : null;
  const chartHost = document.querySelector('[data-testid="chart-canvas"]');
  out.chartCanvas = chartHost ? { w: chartHost.clientWidth, h: chartHost.clientHeight, canvases: chartHost.querySelectorAll('canvas').length } : null;
  const t = document.querySelector('[data-testid="panel-positions"] table');
  if (t) {
    out.posHeaders = Array.from(t.querySelectorAll('thead th')).map((th) => {
      const r = th.getBoundingClientRect();
      return { text: th.textContent.trim(), right: Math.round(r.right), visible: r.right <= window.innerWidth - 2 };
    });
    out.posTableW = Math.round(t.getBoundingClientRect().width);
  }
  out.doc = { sh: document.documentElement.scrollHeight, ih: window.innerHeight };
  return out;
});
console.log(JSON.stringify(info, null, 2));
await browser.close();