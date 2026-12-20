import { useEffect, useRef, useState } from 'react';
import { AreaSeries, LineSeries, createChart, type IChartApi, type ISeriesApi, type UTCTimestamp } from 'lightweight-charts';
import type { Book, PerformanceResponse } from '../types';
import { SAMPLE_SIZE_FLOOR, formatFixed, formatInt, formatR, formatRatio } from '../lib/decimal';
import { Panel, Tag, signedClassNumber } from './primitives';

export interface SessionPnlProps {
  /** Big plain number: session/day PnL for the active book. */
  dayPnl: string | null;
  /** Realized vs unrealized, always shown apart. */
  realizedToday: string | null;
  unrealized: string | null;
  equity: string | null;
  peakEquity: string | null;
  drawdownPct: number | null;
  /** Intraday equity curve points, newest last. */
  equityCurve: { ts: string; value: string }[];
  perf: PerformanceResponse | null;
  book: Book;
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  /** Closed-trade count for the active book, used for the sample-size gate. */
  closedTrades: number | null;
  sampleSizeOk: boolean | null;
  winRate: number | null;
  profitFactor: number | null;
  expectancyR: number | null;
}

/**
 * Panel 8 — session PnL.
 *
 *  • ONE large PLAIN headline number (no glow / pulse / celebration — asserted by test);
 *  • intraday equity curve (lightweight-charts v5 area+line series);
 *  • a row of win rate / trades / profit factor that reads `n/a` until the sample
 *    reaches 30 closed trades, with the sample size always displayed next to it.
 */
export function SessionPnl({
  dayPnl,
  realizedToday,
  unrealized,
  equity,
  peakEquity,
  drawdownPct,
  equityCurve,
  perf,
  book,
  state,
  errorText,
  onRetry,
  stale,
  closedTrades,
  sampleSizeOk,
  winRate,
  profitFactor,
  expectancyR,
}: SessionPnlProps) {
  // Callback ref in state: the Panel renders children only once it leaves `loading`.
  const [container, setContainer] = useState<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const areaRef = useRef<ISeriesApi<'Area'> | null>(null);
  const lineRef = useRef<ISeriesApi<'Line'> | null>(null);

  useEffect(() => {
    if (!container) return;
    const chart = createChart(container, {
      autoSize: true,
      layout: {
        background: { color: 'transparent' },
        textColor: '#8b949e',
        fontSize: 10,
        fontFamily: 'ui-monospace, "Cascadia Mono", "SF Mono", Menlo, Consolas, monospace',
        attributionLogo: false,
      },
      grid: { vertLines: { visible: false }, horzLines: { color: 'rgba(31,38,48,0.5)' } },
      rightPriceScale: { borderColor: '#1f2630', scaleMargins: { top: 0.15, bottom: 0.1 } },
      timeScale: { borderColor: '#1f2630', timeVisible: true, secondsVisible: false },
      crosshair: { horzLine: { visible: true, labelVisible: true }, vertLine: { visible: true, labelVisible: true } },
      handleScale: false,
      handleScroll: false,
      localization: { priceFormatter: (p: number) => formatFixed(String(p), { dp: 3 }) },
    });
    areaRef.current = chart.addSeries(AreaSeries, {
      lineColor: '#3b82f6',
      topColor: 'rgba(59,130,246,0.28)',
      bottomColor: 'rgba(59,130,246,0.02)',
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: true,
    });
    lineRef.current = chart.addSeries(LineSeries, {
      color: '#8b5cf6',
      lineWidth: 1,
      lineStyle: 2,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });
    chartRef.current = chart;
    return () => {
      chartRef.current = null;
      areaRef.current = null;
      lineRef.current = null;
      chart.remove();
    };
  }, [container]);

  useEffect(() => {
    const area = areaRef.current;
    const line = lineRef.current;
    const chart = chartRef.current;
    if (!area || !chart) return;

    // The intraday curve for the active book; other books are overlaid as a dashed line.
    const ownPoints = equityCurve
      .map((p) => ({ time: toUtc(Math.floor(Date.parse(p.ts) / 1000)), value: Number(p.value) }))
      .filter((p) => Number.isFinite(p.time) && Number.isFinite(p.value))
      .sort((a, b) => a.time - b.time);
    area.setData(ownPoints);

    // Only books on a comparable scale are overlaid. The code-only shadow book starts at
    // BENCHMARK_BALANCE (10,000 USDT) while PAPER starts at 20 USDT, so mixing them would
    // flatten the active book's curve against the shadow's axis.
    const activeEquity = equityCurve.length > 0 ? Number(equityCurve[equityCurve.length - 1].value) : null;
    const comparable =
      activeEquity === null
        ? []
        : (perf?.series.equity ?? []).filter(
            (p) => p.book !== book && Math.abs(Number(p.value)) <= Math.abs(activeEquity) * 5,
          );
    const other = comparable
      .map((p) => ({ time: toUtc(Math.floor(Date.parse(p.ts) / 1000)), value: Number(p.value) }))
      .filter((p) => Number.isFinite(p.time) && Number.isFinite(p.value))
      .sort((a, b) => a.time - b.time);
    line?.setData(other);

    if (ownPoints.length > 0) chart.timeScale().fitContent();
  }, [equityCurve, perf, book, container]);

  const trades = perf?.books.find((b) => b.book === book)?.trades ?? closedTrades;
  const ok = sampleSizeOk ?? (trades !== null && trades !== undefined ? trades >= SAMPLE_SIZE_FLOOR : false);
  const sampleLabel =
    trades === null || trades === undefined
      ? 'n/a'
      : `${formatInt(trades)} / ${SAMPLE_SIZE_FLOOR}`;

  return (
    <Panel
      title="Session PnL"
      subtitle={`${book} · ${ok ? 'sample size reached' : 'sample too small'}`}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No session data yet"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-session"
      testId="panel-session"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1.5">
          <Tag kind={ok ? 'long' : 'warn'} title="Closed trades used for the statistics below">
            n {sampleLabel}
          </Tag>
          {!ok ? (
            <span className="label-b text-ink3" title={`Statistics read n/a below ${SAMPLE_SIZE_FLOOR} closed trades`}>
              &lt;{SAMPLE_SIZE_FLOOR} → n/a
            </span>
          ) : null}
        </span>
      }
    >
      {/* Headline: plain text, deliberately no animation class of any kind. */}
      <div className="flex items-end gap-4 px-2 py-1 border-b border-line shrink-0">
        <div className="flex flex-col">
          <span className="label">session pnl ({book})</span>
          <span
            className={`text-hero num leading-none ${signedClassNumber(dayPnl === null ? null : Number(dayPnl))}`}
            data-testid="session-headline-pnl"
            data-plain-number="true"
          >
            {dayPnl === null ? 'n/a' : formatFixed(dayPnl, { dp: 2, signed: true })}
          </span>
        </div>
        <div className="flex flex-col gap-0.5 pb-1">
          <span className="flex items-baseline gap-2">
            <span className="label">realized today</span>
            <span className={`num text-[11px] ${signedClassNumber(realizedToday === null ? null : Number(realizedToday))}`} data-testid="session-realized">
              {realizedToday === null ? 'n/a' : formatFixed(realizedToday, { dp: 2, signed: true })}
            </span>
          </span>
          <span className="flex items-baseline gap-2">
            <span className="label">unrealized</span>
            <span className={`num text-[11px] ${signedClassNumber(unrealized === null ? null : Number(unrealized))}`} data-testid="session-unrealized">
              {unrealized === null ? 'n/a' : formatFixed(unrealized, { dp: 2, signed: true })}
            </span>
          </span>
        </div>
        <div className="flex flex-col gap-0.5 pb-1 ml-auto items-end">
          <span className="flex items-baseline gap-2">
            <span className="label">equity</span>
            <span className="num text-[11px]">{equity === null ? 'n/a' : formatFixed(equity, { dp: 2 })}</span>
          </span>
          <span className="flex items-baseline gap-2">
            <span className="label">peak</span>
            <span className="num text-[11px] text-ink2">{peakEquity === null ? 'n/a' : formatFixed(peakEquity, { dp: 2 })}</span>
          </span>
          <span className="flex items-baseline gap-2">
            <span className="label">dd</span>
            <span className="num text-[11px]" style={{ color: 'var(--nd-warning)' }}>
              {drawdownPct === null ? 'n/a' : `${formatFixed(String(-Math.abs(drawdownPct)), { dp: 2 })}%`}
            </span>
          </span>
        </div>
      </div>

      {/* Intraday equity curve. `min-h-[52px]` guarantees a drawable canvas even when the
          panel lands in the shortest grid row. */}
      <div className="flex-1 min-h-[52px] relative" data-testid="session-equity-chart">
        <div ref={setContainer} className="absolute inset-0" />
        {equityCurve.length === 0 ? (
          <div className="state-block">No intraday equity points</div>
        ) : null}
      </div>

      {/* Win rate · trades · profit factor · expectancy, all sample-gated. */}
      <div
        className="grid grid-cols-4 gap-x-2 border-t border-line px-2 py-1 shrink-0"
        data-testid="session-stats"
      >
        <SessionStat label="win rate" value={winRate} format={(v) => `${formatRatio(v * 100, 1)}%`} ok={ok} testId="stat-win-rate" />
        <SessionStat label="trades" value={trades ?? null} format={(v) => formatInt(v)} ok testId="stat-trades" alwaysShow />
        <SessionStat label="profit factor" value={profitFactor} format={(v) => formatRatio(v, 2)} ok={ok} testId="stat-profit-factor" />
        <SessionStat label="expectancy" value={expectancyR} format={(v) => formatR(v)} ok={ok} testId="stat-expectancy" />
      </div>
      <div className="px-2 pb-1 shrink-0">
        <span className="label-b text-ink3" data-testid="sample-size-note">
          sample: {sampleLabel} closed trades {ok ? '— statistics active' : `— win rate, profit factor and expectancy read n/a below ${SAMPLE_SIZE_FLOOR}`}
        </span>
      </div>
    </Panel>
  );
}

function SessionStat({
  label,
  value,
  format,
  ok,
  testId,
  alwaysShow = false,
}: {
  label: string;
  value: number | null;
  format: (v: number) => string;
  ok: boolean;
  testId: string;
  alwaysShow?: boolean;
}) {
  const showNa = value === null || value === undefined || (!ok && !alwaysShow);
  const text = showNa ? 'n/a' : format(value as number);
  return (
    <div className="flex flex-col" title={showNa && !alwaysShow ? `n/a until ${SAMPLE_SIZE_FLOOR} closed trades` : undefined}>
      <span className="label">{label}</span>
      <span
        className={`num text-base2 ${showNa ? 'text-ink3' : 'text-ink'}`}
        data-testid={testId}
        data-na={showNa ? 'true' : 'false'}
      >
        {text}
      </span>
    </div>
  );
}

/** Seconds → lightweight-charts `UTCTimestamp` (its `Time` is nominal, not `number`). */
function toUtc(seconds: number): UTCTimestamp {
  return seconds as UTCTimestamp;
}
