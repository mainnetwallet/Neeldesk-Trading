import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AreaSeries, LineSeries, createChart, type IChartApi, type ISeriesApi, type UTCTimestamp } from 'lightweight-charts';
import { api, errorMessage } from '../api/client';
import type { PerfBucket, PerformanceResponse, PerfWindow } from '../types';
import { SAMPLE_SIZE_FLOOR, formatFixed, formatInt, formatRatio } from '../lib/decimal';
import { EmptyState, ErrorState, LoadingState, Metric, Panel, Sparkline, Tag, signedClassNumber } from '../components/primitives';

type State = 'loading' | 'ready' | 'empty' | 'error';

const WINDOWS: PerfWindow[] = ['today', '7d', '30d', 'all'];

/**
 * Performance — AI vs code-only shadow vs buy-and-hold, by setup/symbol/regime,
 * with equity and drawdown charts and EXPLICIT sample sizes.
 *
 * Every statistic renders `n/a` while `sample_size_ok` is false or the value is null
 * (contract §Conventions: statistics read null until 30 closed trades).
 */
export function PerformancePage() {
  const [window, setWindow] = useState<PerfWindow>('30d');
  const [data, setData] = useState<PerformanceResponse | null>(null);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(
    async (w: PerfWindow, signal?: AbortSignal) => {
      setState('loading');
      try {
        const res = await api.performance(w, signal);
        setData(res);
        const empty = res.books.length === 0 && res.series.equity.length === 0;
        setState(empty ? 'empty' : 'ready');
        setError(null);
      } catch (e) {
        if (signal?.aborted) return;
        setError(errorMessage(e));
        setState('error');
      }
    },
    [],
  );

  useEffect(() => {
    const ac = new AbortController();
    void load(window, ac.signal);
    return () => ac.abort();
  }, [window, load]);

  const books = data?.books ?? [];

  return (
    <div className="h-full min-h-0 overflow-y-auto panel-scroll p-1 flex flex-col gap-1" data-testid="performance-page">
      <Panel
        title="Performance"
        subtitle={data ? `window ${data.window}` : undefined}
        state={state === 'loading' && !data ? 'loading' : 'ready'}
        aside={
          <span className="flex items-center gap-1" role="group" aria-label="Performance window">
            {WINDOWS.map((w) => (
              <button
                key={w}
                type="button"
                className={`btn px-1 py-0 ${w === window ? 'btn-ok' : ''}`}
                aria-pressed={w === window}
                onClick={() => setWindow(w)}
                data-testid={`perf-window-${w}`}
              >
                {w}
              </button>
            ))}
          </span>
        }
        testId="panel-performance"
        bodyClassName="p-2 flex flex-col gap-3"
      >
        {state === 'error' ? (
          <ErrorState label={error ?? 'Failed to load performance'} onRetry={() => void load(window)} />
        ) : state === 'empty' ? (
          <EmptyState label="No performance data for this window" />
        ) : state === 'loading' && !data ? (
          <LoadingState label="Loading performance" />
        ) : data ? (
          <>
            {/* Head-to-head verdicts */}
            <section className="grid grid-cols-2 gap-2" data-testid="perf-verdicts">
              <Versus
                title="AI vs code-only shadow"
                rows={[
                  ['AI net %', formatRatio(data.versus_shadow.ai_net_pct, 2)],
                  ['Shadow net %', formatRatio(data.versus_shadow.shadow_net_pct, 2)],
                  ['Verdict', data.versus_shadow.verdict],
                  ['Sample ok', data.versus_shadow.sample_size_ok ? 'yes' : `no — below ${SAMPLE_SIZE_FLOOR} closed trades`],
                ]}
                flagged={!data.versus_shadow.sample_size_ok}
                testId="versus-shadow"
              />
              <Versus
                title={`AI vs buy & hold (${data.versus_buy_hold.symbol})`}
                rows={[
                  ['Buy & hold %', formatRatio(data.versus_buy_hold.buy_hold_pct, 2)],
                  ['AI %', formatRatio(data.versus_buy_hold.ai_pct, 2)],
                  ['Vol matched', data.versus_buy_hold.vol_matched ? 'yes' : 'no — not a like-for-like comparison'],
                ]}
                flagged={!data.versus_buy_hold.vol_matched}
                testId="versus-buyhold"
              />
            </section>

            {/* Per-book statistics with explicit sample sizes */}
            <section>
              <h3 className="label m-0 mb-1">Books · statistics with explicit sample sizes</h3>
              <table className="dtable" data-testid="perf-books">
                <thead>
                  <tr>
                    <th>book</th>
                    <th className="text-right">net pnl</th>
                    <th className="text-right">fees</th>
                    <th className="text-right">funding</th>
                    <th className="text-right" title="LLM cost charged to this book">
                      ai cost
                    </th>
                    <th className="text-right">trades</th>
                    <th className="text-right" title="Sample size gate">
                      sample
                    </th>
                    <th className="text-right" title={`n/a below ${SAMPLE_SIZE_FLOOR} closed trades`}>
                      win rate
                    </th>
                    <th className="text-right">expectancy</th>
                    <th className="text-right">profit factor</th>
                    <th className="text-right">sharpe</th>
                    <th className="text-right">avg r</th>
                    <th className="text-right">max dd</th>
                  </tr>
                </thead>
                <tbody>
                  {books.map((b) => (
                    <tr key={b.book} data-testid={`perf-book-${b.book}`}>
                      <td>
                        <span className="flex items-center gap-1">
                          <span className="text-ink">{b.label}</span>
                          <Tag kind={b.book === 'LIVE' ? 'live' : b.book === 'SHADOW' ? 'warn' : 'paper'}>{b.book}</Tag>
                        </span>
                      </td>
                      <td className="text-right">
                        <span className={`num text-[11px] ${signedClassNumber(Number(b.net_pnl))}`}>
                          {formatFixed(b.net_pnl, { dp: 2, signed: true })}
                        </span>
                      </td>
                      <td className="text-right num text-[11px] text-ink2">{formatFixed(b.fees, { dp: 4 })}</td>
                      <td className="text-right num text-[11px] text-ink2">{formatFixed(b.funding, { dp: 4 })}</td>
                      <td className="text-right num text-[11px] text-ink2">{formatFixed(b.ai_cost, { dp: 4 })}</td>
                      <td className="text-right num text-[11px]" data-testid={`perf-trades-${b.book}`}>
                        {formatInt(b.trades)}
                      </td>
                      <td className="text-right">
                        <Tag kind={b.sample_size_ok ? 'long' : 'warn'} test-id={`perf-sample-${b.book}`}>
                          {b.sample_size_ok ? 'ok' : `${formatInt(b.trades)}/${SAMPLE_SIZE_FLOOR}`}
                        </Tag>
                      </td>
                      <td className="text-right">
                        <Stat v={b.win_rate} ok={b.sample_size_ok} fmt={(x) => `${formatRatio(x * 100, 1)}%`} testId={`perf-winrate-${b.book}`} />
                      </td>
                      <td className="text-right">
                        <Stat v={b.expectancy_r} ok={b.sample_size_ok} fmt={(x) => `${formatRatio(x, 2)}R`} testId={`perf-expectancy-${b.book}`} />
                      </td>
                      <td className="text-right">
                        <Stat v={b.profit_factor} ok={b.sample_size_ok} fmt={(x) => formatRatio(x, 2)} testId={`perf-pf-${b.book}`} />
                      </td>
                      <td className="text-right">
                        <Stat v={b.sharpe} ok={b.sample_size_ok} fmt={(x) => formatRatio(x, 2)} testId={`perf-sharpe-${b.book}`} />
                      </td>
                      <td className="text-right">
                        <Stat v={b.avg_r} ok={b.sample_size_ok} fmt={(x) => `${formatRatio(x, 2)}R`} testId={`perf-avgr-${b.book}`} />
                      </td>
                      <td className="text-right num text-[11px]">{formatRatio(b.max_drawdown_pct, 2)}%</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>

            {/* Equity + drawdown */}
            <section className="grid grid-cols-2 gap-2">
              <EquityChart data={data} />
              <DrawdownChart data={data} />
            </section>

            {/* By setup / symbol / regime */}
            <section className="grid grid-cols-3 gap-2">
              <BucketTable title="By setup" rows={data.by_setup} keyName="setup" testId="by-setup" />
              <BucketTable title="By symbol" rows={data.by_symbol} keyName="symbol" testId="by-symbol" />
              <BucketTable title="By regime" rows={data.by_regime} keyName="regime" testId="by-regime" />
            </section>
          </>
        ) : null}
      </Panel>
    </div>
  );
}

function Stat({
  v,
  ok,
  fmt,
  testId,
}: {
  v: number | null;
  ok: boolean;
  fmt: (x: number) => string;
  testId?: string;
}) {
  const na = v === null || v === undefined || !ok;
  return (
    <span
      className={`num text-[11px] ${na ? 'text-ink3' : signedClassNumber(v)}`}
      data-testid={testId}
      data-na={na ? 'true' : 'false'}
      title={na && v !== null ? `n/a until ${SAMPLE_SIZE_FLOOR} closed trades` : undefined}
    >
      {na ? 'n/a' : fmt(v as number)}
    </span>
  );
}

function Versus({
  title,
  rows,
  flagged,
  testId,
}: {
  title: string;
  rows: [string, string][];
  flagged: boolean;
  testId: string;
}) {
  return (
    <div className="border border-line p-2" data-testid={testId}>
      <h3 className="label m-0 mb-1">{title}</h3>
      <div className="grid grid-cols-2 gap-x-3 gap-y-0.5">
        {rows.map(([k, v]) => (
          <span key={k} className="flex items-baseline justify-between gap-2">
            <span className="label">{k}</span>
            <span className="num text-[11px]">{v}</span>
          </span>
        ))}
      </div>
      {flagged ? (
        <p className="m-0 mt-1 text-[10.5px]" style={{ color: 'var(--nd-warning)' }}>
          Not statistically supported: sample below {SAMPLE_SIZE_FLOOR} closed trades.
        </p>
      ) : null}
    </div>
  );
}

function BucketTable({
  title,
  rows,
  keyName,
  testId,
}: {
  title: string;
  rows: PerfBucket[];
  keyName: 'setup' | 'symbol' | 'regime';
  testId: string;
}) {
  return (
    <div className="border border-line" data-testid={testId}>
      <h3 className="label m-0 px-2 py-1 border-b border-line">{title}</h3>
      <table className="dtable">
        <thead>
          <tr>
            <th>{keyName}</th>
            <th className="text-right" title="AI book net PnL">
              ai
            </th>
            <th className="text-right" title="AI book trades">
              n
            </th>
            <th className="text-right" title="AI expectancy (R) — n/a below 30 closed trades">
              ai exp
            </th>
            <th className="text-right" title="Code-only shadow net PnL">
              shadow
            </th>
            <th className="text-right" title="Shadow trades">
              n
            </th>
            <th className="text-right" title="Shadow expectancy (R)">
              sh exp
            </th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={`${r[keyName] ?? i}`}>
              <td className="text-ink">{r[keyName] ?? 'n/a'}</td>
              <td className="text-right">
                <span className={`num text-[11px] ${signedClassNumber(r.ai ? Number(r.ai.net_pnl) : null)}`}>
                  {r.ai ? formatFixed(r.ai.net_pnl, { dp: 2, signed: true }) : 'n/a'}
                </span>
              </td>
              <td className="text-right num text-[11px] text-ink2">{r.ai ? formatInt(r.ai.trades) : 'n/a'}</td>
              <td className="text-right">
                <span className="num text-[11px]" data-na={r.ai?.expectancy_r === null ? 'true' : 'false'}>
                  {r.ai?.expectancy_r === null || r.ai?.expectancy_r === undefined ? 'n/a' : `${formatRatio(r.ai.expectancy_r, 2)}R`}
                </span>
              </td>
              <td className="text-right">
                <span className={`num text-[11px] ${signedClassNumber(r.shadow ? Number(r.shadow.net_pnl) : null)}`}>
                  {r.shadow ? formatFixed(r.shadow.net_pnl, { dp: 2, signed: true }) : 'n/a'}
                </span>
              </td>
              <td className="text-right num text-[11px] text-ink2">{r.shadow ? formatInt(r.shadow.trades) : 'n/a'}</td>
              <td className="text-right">
                <span className="num text-[11px]">
                  {r.shadow?.expectancy_r === null || r.shadow?.expectancy_r === undefined
                    ? 'n/a'
                    : `${formatRatio(r.shadow.expectancy_r, 2)}R`}
                </span>
              </td>
            </tr>
          ))}
          {rows.length === 0 ? (
            <tr>
              <td colSpan={7} className="text-ink3">
                No buckets reported
              </td>
            </tr>
          ) : null}
        </tbody>
      </table>
    </div>
  );
}

function EquityChart({ data }: { data: PerformanceResponse }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const aiRef = useRef<ISeriesApi<'Area'> | null>(null);
  const otherRef = useRef<ISeriesApi<'Line'> | null>(null);

  useEffect(() => {
    const container = ref.current;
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
      rightPriceScale: { borderColor: '#1f2630' },
      timeScale: { borderColor: '#1f2630', timeVisible: true, secondsVisible: false },
      handleScale: false,
    });
    aiRef.current = chart.addSeries(AreaSeries, {
      lineColor: '#3b82f6',
      topColor: 'rgba(59,130,246,0.25)',
      bottomColor: 'rgba(59,130,246,0.02)',
      lineWidth: 1,
      priceLineVisible: false,
    });
    otherRef.current = chart.addSeries(LineSeries, {
      color: '#8b5cf6',
      lineWidth: 1,
      lineStyle: 2,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    chartRef.current = chart;
    return () => {
      chartRef.current = null;
      aiRef.current = null;
      otherRef.current = null;
      chart.remove();
    };
  }, []);

  useEffect(() => {
    const points = data.series.equity;
    if (!aiRef.current || !chartRef.current) return;
    const primary = points.filter((p) => p.book === 'PAPER');
    const secondary = points.filter((p) => p.book !== 'PAPER');
    const map = (arr: typeof points) =>
      arr
        .map((p) => ({ time: toUtc(Math.floor(Date.parse(p.ts) / 1000)), value: Number(p.value) }))
        .filter((p) => Number.isFinite(p.time) && Number.isFinite(p.value))
        .sort((a, b) => a.time - b.time);
    aiRef.current.setData(map(primary));
    otherRef.current?.setData(map(secondary));
    if (primary.length > 0) chartRef.current.timeScale().fitContent();
  }, [data]);

  return (
    <div className="border border-line" data-testid="equity-chart">
      <h3 className="label m-0 px-2 py-1 border-b border-line">
        Equity · PAPER (solid) vs shadow/other (dashed)
      </h3>
      <div ref={ref} style={{ height: 190 }} />
    </div>
  );
}

function DrawdownChart({ data }: { data: PerformanceResponse }) {
  const ref = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<'Area'> | null>(null);

  useEffect(() => {
    const container = ref.current;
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
      rightPriceScale: { borderColor: '#1f2630' },
      timeScale: { borderColor: '#1f2630', timeVisible: true, secondsVisible: false },
      handleScale: false,
    });
    seriesRef.current = chart.addSeries(AreaSeries, {
      lineColor: '#ef5350',
      topColor: 'rgba(239,83,80,0.02)',
      bottomColor: 'rgba(239,83,80,0.28)',
      lineWidth: 1,
      priceLineVisible: false,
      invertFilledArea: false,
    });
    chartRef.current = chart;
    return () => {
      chartRef.current = null;
      seriesRef.current = null;
      chart.remove();
    };
  }, []);

  useEffect(() => {
    if (!seriesRef.current || !chartRef.current) return;
    const points = data.series.drawdown
      .map((p) => ({ time: toUtc(Math.floor(Date.parse(p.ts) / 1000)), value: p.value }))
      .filter((p) => Number.isFinite(p.time) && Number.isFinite(p.value))
      .sort((a, b) => a.time - b.time);
    seriesRef.current.setData(points);
    if (points.length > 0) chartRef.current.timeScale().fitContent();
  }, [data]);

  const worst = useMemo(
    () => (data.series.drawdown.length ? Math.min(...data.series.drawdown.map((p) => p.value)) : null),
    [data],
  );

  return (
    <div className="border border-line" data-testid="drawdown-chart">
      <h3 className="label m-0 px-2 py-1 border-b border-line flex items-center justify-between">
        <span>Drawdown % · worst {worst === null ? 'n/a' : `${formatFixed(String(worst), { dp: 2 })}%`}</span>
        <Sparkline
          values={data.series.drawdown.slice(-40).map((p) => p.value)}
          width={70}
          height={12}
          stroke="var(--nd-short)"
          ariaLabel="recent drawdown"
        />
      </h3>
      <div ref={ref} style={{ height: 190 }} />
    </div>
  );
}

export function PerformanceMetricRow({ data }: { data: PerformanceResponse }) {
  const first = data.books[0];
  return (
    <div className="grid grid-cols-4 gap-2">
      <Metric label="trades">{first ? formatInt(first.trades) : 'n/a'}</Metric>
      <Metric label="sample">{first?.sample_size_ok ? 'ok' : `below ${SAMPLE_SIZE_FLOOR}`}</Metric>
      <Metric label="win rate">{first?.win_rate === null || !first?.sample_size_ok ? 'n/a' : formatRatio(first.win_rate * 100, 1)}</Metric>
      <Metric label="expectancy">{first?.expectancy_r === null || !first?.sample_size_ok ? 'n/a' : `${formatRatio(first.expectancy_r, 2)}R`}</Metric>
    </div>
  );
}

/** Seconds → lightweight-charts `UTCTimestamp` (its `Time` is nominal, not `number`). */
function toUtc(seconds: number): UTCTimestamp {
  return seconds as UTCTimestamp;
}
