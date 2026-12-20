import { expect, test } from '@playwright/test';
import { DESK_PANELS, gotoMock, panelBoxes, waitForDesk } from './helpers';

/**
 * Mobile (≤480px) layout: a REORDERED single column, not a shrunk desktop grid.
 *
 * The order is contractual: chart → positions → session PnL → feeds. The assertion below
 * compares real bounding boxes: each panel's `y` must be at or below the previous panel's
 * `y + height`, and every panel must span the full content width.
 */
test.describe('mobile layout @390px', () => {
  test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

  const MOBILE_ORDER = [
    'panel-strip',
    'panel-chart',
    'panel-positions',
    'panel-session',
    'panel-matrix',
    'panel-exec',
    'panel-depth',
    'panel-tape',
  ] as const;

  test('the viewport really is 390px wide (no desktop media query leaking in)', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);
    const viewport = await page.evaluate(() => ({ width: window.innerWidth, height: window.innerHeight }));
    expect(viewport.width).toBe(390);
  });

  test('panels stack in a single reordered column', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    const boxes = await panelBoxes(page, MOBILE_ORDER);
    expect(boxes, 'all mobile panels should be laid out').toHaveLength(MOBILE_ORDER.length);

    // The DOM order and the visual order must agree with the contractual order.
    expect(boxes.map((b) => b.testId)).toEqual([...MOBILE_ORDER]);

    for (let i = 1; i < boxes.length; i++) {
      const previous = boxes[i - 1];
      const current = boxes[i];
      expect(
        current.y,
        `${current.testId} (y=${current.y}) must start at or below the bottom of ${previous.testId} (y=${previous.y} + h=${previous.height})`,
      ).toBeGreaterThanOrEqual(previous.y + previous.height - 1);
    }

    // A single column: every panel starts at the same left edge.
    for (let i = 1; i < boxes.length; i++) {
      expect(Math.round(boxes[i].x), `${boxes[i].testId} should start at the same left edge`).toBe(
        Math.round(boxes[0].x),
      );
    }

    // …and each one is as wide as the column, so nothing sits side by side.
    const widths = boxes.map((b) => b.width);
    expect(Math.max(...widths) - Math.min(...widths), 'all panels should share one column width').toBeLessThanOrEqual(2);

    // Every panel spans the viewport width (minus a small gutter).
    for (const box of boxes) {
      expect(box.width, `${box.testId} should span the mobile column`).toBeGreaterThan(300);
    }
  });

  test('the chart is the first data panel and positions come next', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    const boxes = await panelBoxes(page, MOBILE_ORDER);
    const byId = new Map(boxes.map((b) => [b.testId, b]));
    const chart = byId.get('panel-chart')!;
    const positions = byId.get('panel-positions')!;
    const session = byId.get('panel-session')!;
    const tape = byId.get('panel-tape')!;

    expect(chart.y).toBeLessThan(positions.y);
    expect(positions.y).toBeLessThan(session.y);
    expect(session.y).toBeLessThan(tape.y);
  });

  test('the mobile view is scrollable (it is a page, not a clipped grid)', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    const metrics = await page.evaluate(() => ({
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
    }));
    // The reordered column is expected to be taller than one viewport.
    expect(metrics.scrollHeight).toBeGreaterThan(metrics.innerHeight);
  });

  test('no horizontal overflow at 390px', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(
      overflow.scrollWidth,
      `horizontal scrollWidth (${overflow.scrollWidth}) must not exceed the viewport (${overflow.innerWidth})`,
    ).toBeLessThanOrEqual(overflow.innerWidth + 1);
  });

  test('every mobile panel keeps a readable state attribute', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);
    for (const testId of DESK_PANELS) {
      const state = await page.getByTestId(testId).getAttribute('data-state');
      expect(['loading', 'ready', 'empty', 'error']).toContain(state);
    }
  });
});