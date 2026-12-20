import { chromium } from '@playwright/test';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
const page = await ctx.newPage();
await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
await page.waitForTimeout(3000);

const info = await page.evaluate(() => {
  const out = {};
  for (const id of ['panel-positions', 'panel-matrix', 'panel-session', 'panel-exec', 'panel-depth', 'panel-tape']) {
    const panel = document.querySelector(`[data-testid="${id}"]`);
    if (!panel) continue;
    const scrollables = Array.from(panel.querySelectorAll('*')).filter((el) => el.scrollWidth > el.clientWidth + 1);
    out[id] = {
      w: panel.clientWidth,
      h: panel.clientHeight,
      overflowing: scrollables.slice(0, 4).map((el) => ({
        tag: el.tagName,
        cls: String(el.className).slice(0, 50),
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
      })),
    };
  }
  // The session equity chart host
  const eq = document.querySelector('[data-testid="session-equity-chart"]');
  out.sessionChart = eq ? { w: eq.clientWidth, h: eq.clientHeight, canvases: eq.querySelectorAll('canvas').length } : null;
  // Position table column count and last header visibility
  const posTable = document.querySelector('[data-testid="panel-positions"] table');
  if (posTable) {
    const headers = Array.from(posTable.querySelectorAll('thead th')).map((th) => {
      const r = th.getBoundingClientRect();
      return { text: th.textContent.trim(), x: Math.round(r.x), right: Math.round(r.right), visible: r.right <= window.innerWidth };
    });
    out.posHeaders = headers;
    out.posTableW = Math.round(posTable.getBoundingClientRect().width);
  }
  return out;
});
console.log(JSON.stringify(info, null, 2));
await browser.close();