import { expect, test } from '@playwright/test';
import { DESK_PANELS, gotoMock, waitForDesk } from './helpers';

/**
 * Explicit `loading` / `empty` / `error` / `stale` coverage for the Desk page.
 *
 * The contract (§10) requires every panel to implement all four states, and a stale feed
 * must grey the panel and show its age rather than leaving an old number looking live.
 */
test.describe('Desk states', () => {
  test.use({ viewport: { width: 1920, height: 1080 } });

  test('loading: panels declare the loading state before data arrives', async ({ page }) => {
    await gotoMock(page, { scenario: 'loading' });
    // The strip and depth panels are rendered while their requests are still open.
    await expect(page.getByTestId('panel-strip')).toHaveAttribute('data-state', 'loading');
    await expect(page.getByTestId('panel-depth')).toHaveAttribute('data-state', 'loading');
    await expect(page.getByTestId('panel-tape')).toHaveAttribute('data-state', 'loading');
    // A loading panel is announced to assistive tech.
    await expect(page.getByTestId('panel-strip').getByRole('status').first()).toBeVisible();
  });

  test('empty: panels render their empty state with no fabricated numbers', async ({ page }) => {
    await gotoMock(page, { scenario: 'empty' });
    await waitForDesk(page);

    await expect(page.getByTestId('panel-matrix')).toHaveAttribute('data-state', 'empty');
    await expect(page.getByTestId('panel-positions')).toHaveAttribute('data-state', 'empty');
    await expect(page.getByTestId('panel-exec')).toHaveAttribute('data-state', 'empty');
    await expect(page.getByTestId('panel-tape')).toHaveAttribute('data-state', 'empty');

    // The matrix must not invent rows when the API reports none.
    await expect(page.getByTestId('matrix-row-S1')).toHaveCount(0);
    // Empty panels show an explicit empty message, never a zeroed figure.
    await expect(page.getByTestId('panel-positions').getByText(/no open positions/i)).toBeVisible();
  });

  test('error: panels render an error state with a retry affordance', async ({ page }) => {
    await gotoMock(page, { scenario: 'error' });
    await page.getByTestId('desk-grid').waitFor({ state: 'visible' });

    await expect(page.getByTestId('panel-matrix')).toHaveAttribute('data-state', 'error', { timeout: 30_000 });
    await expect(page.getByTestId('panel-positions')).toHaveAttribute('data-state', 'error');
    await expect(page.getByTestId('panel-exec')).toHaveAttribute('data-state', 'error');

    // The error is announced and can be retried.
    await expect(page.getByTestId('panel-exec').getByRole('alert')).toBeVisible();
    await expect(page.getByTestId('panel-positions').getByRole('button', { name: /retry/i })).toBeVisible();
  });

  test('stale: panels grey out and show the age instead of looking live', async ({ page }) => {
    await gotoMock(page, { scenario: 'stale' });
    await waitForDesk(page);

    const strip = page.getByTestId('panel-strip');
    await expect(strip).toHaveAttribute('data-stale', 'true');

    // The greyed treatment is applied to the panel body.
    const body = strip.locator('.panel-body');
    await expect(body).toHaveClass(/panel-stale/);

    // The age is surfaced in the header, so a reader can judge the number.
    await expect(strip.getByText(/stale/i).first()).toBeVisible();

    // At least one stale age tag must be rendered on the desk.
    const staleTags = page.locator('[data-stale="true"]');
    expect(await staleTags.count()).toBeGreaterThan(0);
  });

  test('states never leave a panel without an explicit state attribute', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);
    for (const testId of DESK_PANELS) {
      const state = await page.getByTestId(testId).getAttribute('data-state');
      expect(['loading', 'ready', 'empty', 'error']).toContain(state);
    }
  });
});

test.describe('auth and modals', () => {
  test.use({ viewport: { width: 1920, height: 1080 } });

  test('unauthenticated visits show the login modal and a gated desk', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok', auth: false });
    await expect(page.getByTestId('login-modal')).toBeVisible();
    await expect(page.getByTestId('login-submit')).toBeVisible();
    // Sign-in is blocked until a password is typed.
    await expect(page.getByTestId('login-submit')).toBeDisabled();
    await page.getByTestId('login-password').fill('secret');
    await expect(page.getByTestId('login-submit')).toBeEnabled();
  });

  test('LIVE confirmation states the no-loss-limit risk and shows PAPER evidence', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    await page.getByTestId('switch-live').click();
    await page.getByTestId('toggle-book').click();
    const modal = page.getByTestId('live-confirm-modal');
    await expect(modal).toBeVisible();

    // Plain statement of the risk.
    await expect(modal.getByText(/NO LOSS LIMIT/i).first()).toBeVisible();
    await expect(modal.getByText(/whole account balance is at risk/i).first()).toBeVisible();

    // Gate checks from /api/live/gate.
    await expect(page.getByTestId('gate-checks')).toBeVisible();
    await expect(page.getByTestId('gate-allow_live')).toBeVisible();

    // PAPER evidence: 12 closed trades, so the statistics read n/a.
    await expect(page.getByTestId('evidence-closed-trades')).toContainText('12');
    await expect(page.getByTestId('evidence-expectancy')).toHaveText('n/a');
    await expect(page.getByTestId('evidence-win-rate')).toHaveText('n/a');
    await expect(page.getByTestId('evidence-profit-factor')).toHaveText('n/a');

    // A blocked gate disables the confirm button.
    await expect(page.getByTestId('live-confirm-submit')).toBeDisabled();
    await expect(page.getByTestId('live-gate-blocked')).toBeVisible();

    // Escape closes the modal.
    await page.keyboard.press('Escape');
    await expect(modal).toHaveCount(0);
  });

  test('kill switch asks for confirmation and reports scope', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok' });
    await waitForDesk(page);

    await page.getByTestId('kill-switch').click();
    const modal = page.getByTestId('kill-switch-modal');
    await expect(modal).toBeVisible();
    await expect(modal.getByText(/foreign manual positions/i)).toBeVisible();

    // Confirmation is required before the action unlocks.
    await expect(page.getByTestId('kill-confirm-submit')).toBeDisabled();
    await page.getByTestId('kill-confirm-ack').check();
    await expect(page.getByTestId('kill-confirm-submit')).toBeEnabled();

    await page.keyboard.press('Escape');
    await expect(modal).toHaveCount(0);
  });

  test('LIVE-on is unmistakable: a persistent banner is rendered', async ({ page }) => {
    await gotoMock(page, { scenario: 'ok', live: true });
    await waitForDesk(page);
    const banner = page.getByTestId('live-banner');
    await expect(banner).toBeVisible();
    await expect(banner).toContainText(/LIVE TRADING ENABLED/i);

    // The banner is persistent: it survives navigation to another route.
    await page.getByTestId('nav-scanner').click();
    await expect(page.getByTestId('panel-scanner')).toBeVisible();
    await expect(page.getByTestId('live-banner')).toBeVisible();
  });
});
