import { chromium } from '@playwright/test';
const browser = await chromium.launch({ executablePath: '/usr/bin/chromium', args: ['--no-sandbox'] });
const page = await browser.newPage();
await page.setContent('<div id="c" style="width:600px;height:300px"></div>');
const res = await page.evaluate(async () => {
  const lw = await import('/node_modules/lightweight-charts/dist/lightweight-charts.development.mjs');
  const out = {};
  try {
    const chart = lw.createChart(document.getElementById('c'), {
      autoSize: true,
      layout: { background: { color: 'transparent' }, textColor: '#8b949e', fontSize: 10,
        fontFamily: 'monospace', attributionLogo: false },
    });
    const s = chart.addSeries(lw.CandlestickSeries, { upColor: '#26a69a' });
    s.setData([{ time: 1700000000, open: 1, high: 2, low: 0.5, close: 1.5 }, { time: 1700000600, open: 1.5, high: 2.5, low: 1, close: 2 }]);
    out.ok = true;
    out.canvases = document.querySelectorAll('canvas').length;
  } catch (e) {
    out.ok = false; out.error = String(e && e.stack || e);
  }
  return out;
});
console.log(JSON.stringify(res, null, 2));
await browser.close();
