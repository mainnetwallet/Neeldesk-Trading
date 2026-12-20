import { chromium } from '@playwright/test';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
const page = await ctx.newPage();
page.on('console', m => { if (m.type()==='error') console.log('CONSOLE ERROR:', m.text()); });
page.on('pageerror', e => console.log('PAGE ERROR:', e.message));
await page.goto('http://127.0.0.1:4180/?mock=1&scenario=ok#/desk');
await page.waitForTimeout(3000);
const info = await page.evaluate(() => {
  const q = (id) => document.querySelector(`[data-testid="${id}"]`);
  const boxes = {};
  for (const id of ['panel-strip','panel-chart','panel-positions','panel-session','panel-matrix','panel-exec','panel-depth','panel-tape']) {
    const el = q(id);
    if (el) { const r = el.getBoundingClientRect(); boxes[id] = {x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height), order: getComputedStyle(el).order}; }
  }
  return {
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
    scrollHeight: document.documentElement.scrollHeight,
    bodyScrollHeight: document.body.scrollHeight,
    rootScrollHeight: document.getElementById('root').scrollHeight,
    mainH: document.querySelector('[data-testid="main"]')?.scrollHeight,
    docOverflow: getComputedStyle(document.documentElement).overflow,
    bodyOverflow: getComputedStyle(document.body).overflow,
    boxes,
    gridDisplay: getComputedStyle(q('desk-grid')).display,
  };
});
console.log(JSON.stringify(info, null, 2));
await browser.close();
