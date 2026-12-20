import { chromium } from '@playwright/test';

const BASE = process.env.PROBE_BASE ?? 'http://127.0.0.1:4195';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
const page = await ctx.newPage();
await page.goto(`${BASE}/?mock=1&scenario=ok#/desk`);
await page.waitForTimeout(2600);

const info = await page.evaluate(() => {
  const ids = ['panel-strip', 'panel-chart', 'panel-positions', 'panel-session', 'panel-matrix', 'panel-exec', 'panel-depth', 'panel-tape'];
  const boxes = [];
  for (const id of ids) {
    const el = document.querySelector(`[data-testid="${id}"]`);
    if (!el) continue;
    const r = el.getBoundingClientRect();
    boxes.push({ id, y: Math.round(r.y + window.scrollY), h: Math.round(r.height), x: Math.round(r.x), w: Math.round(r.width) });
  }
  const nav = document.querySelector('[data-testid="leftnav"]');
  const navR = nav ? nav.getBoundingClientRect() : null;
  return {
    scrollHeight: document.documentElement.scrollHeight,
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    innerHeight: window.innerHeight,
    nav: navR ? { w: Math.round(navR.width), h: Math.round(navR.height), y: Math.round(navR.y) } : null,
    navLinks: Array.from(document.querySelectorAll('[data-testid^="nav-"]')).map((a) => {
      const r = a.getBoundingClientRect();
      return { id: a.getAttribute('data-testid'), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width) };
    }),
    boxes,
    stacked: boxes.every((b, i) => i === 0 || b.y >= boxes[i - 1].y + boxes[i - 1].h - 1),
  };
});
console.log(JSON.stringify(info, null, 2));
await page.screenshot({ path: '/tmp/shots/mobile-390.png', fullPage: true });
await browser.close();