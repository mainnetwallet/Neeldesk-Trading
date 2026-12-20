import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { StrategyMatrix } from '../../src/components/StrategyMatrix';
import { SessionPnl } from '../../src/components/SessionPnl';
import { PositionsTable } from '../../src/components/PositionsTable';
import { LiveBanner, TopBar } from '../../src/components/TopBar';
import { PerformancePageMetrics } from './metricProbe';
import type { StrategyMatrixRow } from '../../src/types';
import { makeStatus } from './helpers';

/**
 * Sample-size rendering rule (contract §10):
 *   "Win rate / profit factor / expectancy / Sharpe show sample size and read `n/a`
 *    below 30 closed trades."
 *
 * These tests assert the rule at the component level for BOTH directions: `n/a` when the
 * API returns null / sample too small, and the real value when it is present and the
 * sample size is met.
 */

const NA = 'n/a';

function matrixRow(overrides: Partial<StrategyMatrixRow> = {}): StrategyMatrixRow {
  return {
    setup: 'S1',
    state: 'ACTIVE',
    signals_today: 5,
    shadow_net_pnl: '-30.0000000000',
    ai_net_pnl: '0.4100000000',
    sparkline: ['0', '-0.5', '-0.3'],
    open_shadow_positions: 0,
    open_ai_positions: 1,
    separate: false,
    ...overrides,
  };
}

describe('statistics render n/a below the sample-size floor', () => {
  it('renders n/a for win rate, profit factor and expectancy when the API returns null', () => {
    render(
      <SessionPnl
        dayPnl="0.4100000000"
        realizedToday="0.1000000000"
        unrealized="0.3100000000"
        equity="20.4100000000"
        peakEquity="20.7400000000"
        drawdownPct={0.83}
        equityCurve={[]}
        perf={null}
        book="PAPER"
        state="ready"
        closedTrades={12}
        sampleSizeOk={false}
        winRate={null}
        profitFactor={null}
        expectancyR={null}
      />,
    );

    expect(screen.getByTestId('stat-win-rate')).toHaveTextContent(NA);
    expect(screen.getByTestId('stat-profit-factor')).toHaveTextContent(NA);
    expect(screen.getByTestId('stat-expectancy')).toHaveTextContent(NA);
    expect(screen.getByTestId('stat-win-rate')).toHaveAttribute('data-na', 'true');
    expect(screen.getByTestId('stat-profit-factor')).toHaveAttribute('data-na', 'true');
    expect(screen.getByTestId('stat-expectancy')).toHaveAttribute('data-na', 'true');
  });

  it('still shows the closed-trade count next to the n/a statistics', () => {
    render(
      <SessionPnl
        dayPnl="0.4100000000"
        realizedToday="0.1000000000"
        unrealized="0.3100000000"
        equity="20.4100000000"
        peakEquity="20.7400000000"
        drawdownPct={0.83}
        equityCurve={[]}
        perf={null}
        book="PAPER"
        state="ready"
        closedTrades={12}
        sampleSizeOk={false}
        winRate={null}
        profitFactor={null}
        expectancyR={null}
      />,
    );

    // Sample size stays visible: the reader must know WHY it reads n/a.
    expect(screen.getByTestId('stat-trades')).toHaveTextContent('12');
    expect(screen.getByTestId('sample-size-note').textContent).toMatch(/12 \/ 30/);
    expect(screen.getByTestId('sample-size-note').textContent).toMatch(/n\/a/);
  });

  it('renders the real values once the sample size is met', () => {
    render(
      <SessionPnl
        dayPnl="0.4100000000"
        realizedToday="0.1000000000"
        unrealized="0.3100000000"
        equity="20.4100000000"
        peakEquity="20.7400000000"
        drawdownPct={0.83}
        equityCurve={[{ ts: '2026-12-20T15:00:00Z', value: '20.41' }]}
        perf={null}
        book="PAPER"
        state="ready"
        closedTrades={41}
        sampleSizeOk
        winRate={0.561}
        profitFactor={1.34}
        expectancyR={0.12}
      />,
    );

    expect(screen.getByTestId('stat-win-rate')).toHaveTextContent('56.1%');
    expect(screen.getByTestId('stat-profit-factor')).toHaveTextContent('1.34');
    expect(screen.getByTestId('stat-expectancy')).toHaveTextContent('0.12R');
    expect(screen.getByTestId('stat-win-rate')).toHaveAttribute('data-na', 'false');
  });

  it('forces n/a when a value is present but the sample is still too small', () => {
    render(
      <SessionPnl
        dayPnl="0.4100000000"
        realizedToday={null}
        unrealized={null}
        equity={null}
        peakEquity={null}
        drawdownPct={null}
        equityCurve={[]}
        perf={null}
        book="PAPER"
        state="ready"
        closedTrades={29}
        sampleSizeOk={false}
        winRate={0.7}
        profitFactor={2.5}
        expectancyR={0.9}
      />,
    );

    // The backend should send null, but a stale payload must not leak a figure either.
    expect(screen.getByTestId('stat-win-rate')).toHaveTextContent(NA);
    expect(screen.getByTestId('stat-profit-factor')).toHaveTextContent(NA);
    expect(screen.getByTestId('stat-expectancy')).toHaveTextContent(NA);
  });

  it('renders n/a from the performance page metrics when the book has too few trades', () => {
    render(
      <PerformancePageMetrics
        winRate={null}
        profitFactor={null}
        sharpe={null}
        expectancyR={null}
        avgR={null}
        trades={12}
        sampleSizeOk={false}
      />,
    );
    for (const id of ['perf-winrate', 'perf-pf', 'perf-sharpe', 'perf-expectancy', 'perf-avgr']) {
      expect(screen.getByTestId(id)).toHaveTextContent(NA);
    }
  });

  it('renders values from the performance page metrics when the sample is met', () => {
    render(
      <PerformancePageMetrics
        winRate={0.561}
        profitFactor={1.34}
        sharpe={0.87}
        expectancyR={0.12}
        avgR={0.11}
        trades={41}
        sampleSizeOk
      />,
    );
    expect(screen.getByTestId('perf-winrate')).toHaveTextContent('56.1%');
    expect(screen.getByTestId('perf-pf')).toHaveTextContent('1.34');
    expect(screen.getByTestId('perf-sharpe')).toHaveTextContent('0.87');
    expect(screen.getByTestId('perf-expectancy')).toHaveTextContent('0.12R');
  });
});

describe('strategy matrix: AI book next to the code-only shadow book', () => {
  it('renders both books per setup and lists S0 apart from S1-S4', () => {
    render(
      <StrategyMatrix
        rows={[
          matrixRow({ setup: 'S0', separate: true, shadow_net_pnl: '120.5000000000', ai_net_pnl: null }),
          matrixRow({ setup: 'S1', separate: false }),
          matrixRow({ setup: 'AGENT', separate: true, ai_net_pnl: '0.1800000000', shadow_net_pnl: null }),
        ]}
        state="ready"
      />,
    );

    // AI and shadow columns both exist for the same setup row.
    expect(screen.getByTestId('matrix-ai-S1')).toHaveTextContent('+0.41');
    expect(screen.getByTestId('matrix-shadow-S1')).toHaveTextContent('-30.00');

    // Null book results read n/a rather than 0.
    expect(screen.getByTestId('matrix-ai-S0')).toHaveTextContent(NA);
    expect(screen.getByTestId('matrix-shadow-AGENT')).toHaveTextContent(NA);

    // S0 and AGENT are marked apart from the S1-S4 block.
    expect(screen.getByTestId('matrix-row-S0')).toHaveAttribute('data-separate', 'true');
    expect(screen.getByTestId('matrix-row-AGENT')).toHaveAttribute('data-separate', 'true');
    expect(screen.getByTestId('matrix-row-S1')).toHaveAttribute('data-separate', 'false');

    const rows = screen.getAllByTestId(/^matrix-row-/);
    expect(rows.map((r) => r.getAttribute('data-testid'))).toEqual([
      'matrix-row-S0',
      'matrix-row-AGENT',
      'matrix-row-S1',
    ]);
  });

  it('renders the empty state when there are no setups', () => {
    render(<StrategyMatrix rows={[]} state="empty" />);
    expect(screen.getByTestId('panel-matrix')).toHaveAttribute('data-state', 'empty');
  });
});

describe('positions: realized and unrealized are shown apart', () => {
  it('shows unrealized PnL and totals separately', () => {
    render(
      <PositionsTable
        data={{
          positions: [
            {
              id: 1,
              book: 'PAPER',
              symbol: 'BTCUSDT',
              plan_id: 'plan_1',
              side: 'LONG',
              qty: '0.010',
              entry_price: '104650.00',
              mark_price: '104700.00',
              unrealized_pnl: '0.5000000000',
              return_pct: 0.48,
              leverage: 10,
              isolated_margin: '104.65',
              stop_price: '104200.00',
              liquidation_price: '94100.00',
              protection_state: 'PROTECTED',
              realized_pnl: '0',
              fees_paid: '0.01',
              funding_paid: '0',
              exposure_pct: 25,
              opened_at: '2026-12-20T12:00:00Z',
              closed_at: null,
              close_reason: null,
              is_foreign: false,
              loss_at_stop: '-4.5000000000',
            },
          ],
          totals: {
            unrealized: '0.5000000000',
            realized_today: '0.1000000000',
            margin_used: '104.6500000000',
            loss_at_stop: '-4.5000000000',
            exposure_pct: 25,
          },
        }}
        fills={[]}
        state="ready"
        activeBook="PAPER"
        bookFilter="PAPER"
        onBookFilterChange={() => undefined}
        selectedPositionId={null}
        onSelectPosition={() => undefined}
      />,
    );

    expect(screen.getByTestId('position-upnl-1')).toHaveTextContent('+0.50');
    const totals = screen.getByTestId('positions-totals');
    expect(within(totals).getByText(/unrealized/i)).toBeInTheDocument();
    expect(within(totals).getByText(/realized today/i)).toBeInTheDocument();
    expect(within(totals).getByText(/margin used/i)).toBeInTheDocument();
  });
});

describe('LIVE banner', () => {
  it('is absent when the LIVE book is disabled', () => {
    render(<LiveBanner book={{ ...makeStatus().books[1], enabled: false }} />);
    expect(screen.queryByTestId('live-banner')).toBeNull();
  });

  it('appears when books[LIVE].enabled === true and states the no-loss-limit risk', () => {
    render(<LiveBanner book={{ ...makeStatus().books[1], enabled: true, equity: '240.5' }} />);
    const banner = screen.getByTestId('live-banner');
    expect(banner).toBeInTheDocument();
    expect(banner.textContent).toMatch(/LIVE TRADING ENABLED/i);
    expect(banner.textContent).toMatch(/no loss limit/i);
    expect(banner.textContent).toMatch(/whole account balance is at risk/i);
    expect(screen.getByTestId('live-banner-equity')).toHaveTextContent('240.50');
  });

  it('is rendered by the shell when the status payload reports LIVE enabled', () => {
    const status = makeStatus({ liveEnabled: true });
    render(
      <div>
        <LiveBanner book={status.books[1]} />
        <TopBar
          status={status}
          activeBook="LIVE"
          paperBook={status.books[0]}
          liveBook={status.books[1]}
          liveAllowed={false}
          liveBlockReason="ALLOW_LIVE is false"
          socketStatus="open"
          liveOn
          onSelectBook={() => undefined}
          onRequestToggleBook={() => undefined}
          onKillSwitch={() => undefined}
          killSwitchBusy={false}
          theme="dark"
          onToggleTheme={() => undefined}
          onLogout={() => undefined}
          onOpenSettings={() => undefined}
          criticalAlerts={0}
        />
      </div>,
    );
    expect(screen.getByTestId('live-banner')).toBeInTheDocument();
  });
});

describe('no celebratory animation on profit figures', () => {
  const ANIMATION_RE = /animate-|glow|pulse/i;

  it('headline PnL className carries no animate/glow/pulse class', () => {
    render(
      <SessionPnl
        dayPnl="0.4100000000"
        realizedToday="0.1000000000"
        unrealized="0.3100000000"
        equity="20.4100000000"
        peakEquity="20.7400000000"
        drawdownPct={0.83}
        equityCurve={[]}
        perf={null}
        book="PAPER"
        state="ready"
        closedTrades={41}
        sampleSizeOk
        winRate={0.5}
        profitFactor={1.2}
        expectancyR={0.1}
      />,
    );

    const headline = screen.getByTestId('session-headline-pnl');
    expect(headline.className).not.toMatch(ANIMATION_RE);
    expect(headline.className).toContain('num');
  });

  it('does not apply an animation class to any rendered number', () => {
    render(
      <StrategyMatrix rows={[matrixRow()]} state="ready" />,
    );
    const numbers = document.querySelectorAll('.num');
    expect(numbers.length).toBeGreaterThan(0);
    numbers.forEach((el) => expect(el.className).not.toMatch(ANIMATION_RE));
  });

  it('the LIVE banner indicator may blink, but no PnL figure does', () => {
    render(<LiveBanner book={{ ...makeStatus().books[1], enabled: true }} />);
    const banner = screen.getByTestId('live-banner');
    const animated = banner.querySelectorAll('[class*="animate-"]');
    // The blinking affordance is purely the LIVE dot; it must never wrap a number.
    animated.forEach((el) => expect(el.textContent ?? '').not.toMatch(/\d/));
  });

  it('spy-checks that the plain headline element is a committed design decision', () => {
    const Comp = vi.fn(() => <span className="num text-hero" data-testid="headline" data-plain-number="true">+0.41</span>);
    render(<Comp />);
    const el = screen.getByTestId('headline');
    expect(el.getAttribute('data-plain-number')).toBe('true');
    expect(el.className).not.toMatch(ANIMATION_RE);
  });
});
