import { expect, type Page } from '@playwright/test';

/**
 * Shared helpers for the NEELDESK Playwright suite.
 *
 * The app is served with `VITE_MOCK_API=1`; `?mock=1` is still passed explicitly so the
 * suite also works against a dev server that was not built with the flag. Scenario query
 * parameters drive the loading / empty / error / stale state coverage.
 */

export const DESK_PANELS = [
  'panel-strip',
  'panel-chart',
  'panel-depth',
  'panel-tape',
  'panel-matrix',
  'panel-exec',
  'panel-positions',
  'panel-session',
] as const;

export interface GotoOptions {
  scenario?: 'ok' | 'empty' | 'error' | 'stale' | 'loading';
  live?: boolean;
  auth?: boolean;
  route?: string;
}

/** Open a route in mock mode with an explicit scenario. */
export async function gotoMock(page: Page, options: GotoOptions = {}): Promise<void> {
  const params = new URLSearchParams({ mock: '1' });
  if (options.scenario) params.set('scenario', options.scenario);
  if (options.live) params.set('live', '1');
  if (options.auth === false) params.set('auth', '0');
  const route = options.route ?? 'desk';
  await page.goto(`/?${params.toString()}#/${route}`);
  await page.waitForLoadState('domcontentloaded');
}

/** Wait until the Desk has left its initial loading state. */
export async function waitForDesk(page: Page): Promise<void> {
  await page.getByTestId('desk-grid').waitFor({ state: 'visible' });
  await expect(page.getByTestId('topbar')).toBeVisible();
  // The chart panel leaves `loading` once the REST payload lands.
  await expect(page.getByTestId('panel-chart')).toHaveAttribute('data-state', /ready|empty|error/, {
    timeout: 30_000,
  });
}

export interface ScrollMetrics {
  scrollHeight: number;
  innerHeight: number;
  bodyScrollHeight: number;
  bodyOffsetHeight: number;
  panelsBottom: number;
}

/** Total document height vs. the viewport, for the no-scroll assertion. */
export async function scrollMetrics(page: Page): Promise<ScrollMetrics> {
  return page.evaluate(() => {
    const panels = Array.from(document.querySelectorAll<HTMLElement>('[data-testid^="panel-"]'));
    const panelsBottom = panels.reduce((max, el) => {
      const rect = el.getBoundingClientRect();
      const bottom = rect.top + rect.height;
      return Number.isFinite(bottom) ? Math.max(max, bottom) : max;
    }, 0);
    return {
      scrollHeight: document.documentElement.scrollHeight,
      innerHeight: window.innerHeight,
      bodyScrollHeight: document.body.scrollHeight,
      bodyOffsetHeight: document.body.offsetHeight,
      panelsBottom: Math.round(panelsBottom),
    };
  });
}

export interface Box {
  testId: string;
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Bounding boxes of the Desk panels, for the mobile single-column assertion. */
export async function panelBoxes(page: Page, testIds: readonly string[]): Promise<Box[]> {
  const boxes: Box[] = [];
  for (const testId of testIds) {
    const el = page.getByTestId(testId);
    if ((await el.count()) === 0) continue;
    const box = await el.boundingBox();
    if (box) boxes.push({ testId, ...box });
  }
  return boxes;
}

/** Fail loudly (with context) if a panel is missing or not visible. */
export async function expectPanelsVisible(page: Page, testIds: readonly string[]): Promise<void> {
  for (const testId of testIds) {
    const panel = page.getByTestId(testId);
    await expect(panel, `panel ${testId} should be attached`).toHaveCount(1);
    await expect(panel, `panel ${testId} should be visible`).toBeVisible();
    const box = await panel.boundingBox();
    expect(box, `panel ${testId} should have a layout box`).not.toBeNull();
    expect(box!.height, `panel ${testId} should have a non-zero height`).toBeGreaterThan(20);
    expect(box!.width, `panel ${testId} should have a non-zero width`).toBeGreaterThan(40);
  }
}
