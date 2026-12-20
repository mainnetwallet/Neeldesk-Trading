import { expect, test } from '@playwright/test';
import { DESK_PANELS, expectPanelsVisible, gotoMock, scrollMetrics, waitForDesk } from './helpers';

/**
 * The density benchmark: at 1920x1080 with 100% scaling the Desk must show all nine live
 * panels at once with NO page scroll.
 */
test.describe('Desk density @1920x1080', () => {
  test.use({ viewport: { width: 1920, height: 1080 } });

  test('renders every Desk panel with no page scroll', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    // 1) Every panel is present and visible at the same time.
    await expectPanelsVisible(page, DESK_PANELS);

    // 2) The document must not scroll: scrollHeight <= innerHeight + 1.
    const metrics = await scrollMetrics(page);
    expect(
      metrics.scrollHeight,
      `document scrollHeight (${metrics.scrollHeight}) must not exceed the viewport (${metrics.innerHeight})`,
    ).toBeLessThanOrEqual(metrics.innerHeight + 1);
    expect(
      metrics.bodyScrollHeight,
      `body scrollHeight (${metrics.bodyScrollHeight}) must not exceed the viewport (${metrics.innerHeight})`,
    ).toBeLessThanOrEqual(metrics.innerHeight + 1);

    // 3) Nothing may overflow below the fold either: the lowest panel must fit inside.
    expect(
      metrics.panelsBottom,
      `lowest panel bottom (${metrics.panelsBottom}) must sit inside the viewport`,
    ).toBeLessThanOrEqual(metrics.innerHeight + 1);

    // 4) The page really cannot be scrolled by the user.
    const scrolled = await page.evaluate(() => {
      window.scrollTo(0, 500);
      const y = window.scrollY;
      window.scrollTo(0, 0);
      return y;
    });
    expect(scrolled, 'the page must not be scrollable at 1080p').toBeLessThanOrEqual(1);
  });

  test('the density budget is not achieved by shrinking the panels below usability', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    // A shrink-to-fit regression shows up as a collapsed chart or an unreadable body.
    const chart = await page.getByTestId('panel-chart').boundingBox();
    expect(chart!.height).toBeGreaterThan(180);
    const session = await page.getByTestId('panel-session').boundingBox();
    expect(session!.height).toBeGreaterThan(120);
    const tape = await page.getByTestId('panel-tape').boundingBox();
    expect(tape!.height).toBeGreaterThan(60);
  });

  test('the nine desk panels are laid out in a genuine multi-column grid', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    const distinctLefts = await page.evaluate(() => {
      const lefts = new Set<number>();
      document.querySelectorAll<HTMLElement>('[data-testid^="panel-"]').forEach((el) => {
        lefts.add(Math.round(el.getBoundingClientRect().left));
      });
      return lefts.size;
    });
    // At 1920px the grid uses three columns plus the full-width strip.
    expect(distinctLefts).toBeGreaterThanOrEqual(3);
  });

  test('every Desk panel exposes a lifecycle state attribute', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);
    for (const testId of DESK_PANELS) {
      const state = await page.getByTestId(testId).getAttribute('data-state');
      expect(['loading', 'ready', 'empty', 'error'], `${testId} must declare a state`).toContain(state);
    }
  });
});

/** The remaining routes must remain reachable and render their own content. */
test.describe('navigation', () => {
  const routes: [string, string][] = [
    ['scanner', 'panel-scanner'],
    ['meetings', 'panel-meetings-list'],
    ['journal', 'panel-journal'],
    ['performance', 'panel-performance'],
    ['playbook', 'panel-setups'],
    ['backtest', 'panel-backtest-form'],
    ['settings', 'panel-settings'],
  ];

  for (const [route, panel] of routes) {
    test(`${route} route renders ${panel}`, async ({ page }) => {
      await gotoMock(page, { scenario: 'ok', route });
      await expect(page.getByTestId(panel)).toBeVisible({ timeout: 30_000 });
    });
  }
});
