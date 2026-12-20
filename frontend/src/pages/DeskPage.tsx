import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, errorMessage } from '../api/client';
import { useLiveChannel } from '../api/useLiveChannel';
import type {
  Book,
  ChartResponse,
  DataQuality,
  DepthResponse,
  ExecutionEvent,
  FillRow,
  MarketStripResponse,
  PerformanceResponse,
  PositionRow,
  PositionsResponse,
  Regime,
  StrategyMatrixRow,
  TapeResponse,
} from '../types';
import { useStore } from '../state/store';
import type { ConnectionStatus } from '../api/live';
import { CandleChart } from '../components/CandleChart';
import { DepthLadder } from '../components/DepthLadder';
import { ExecutionFeed } from '../components/ExecutionFeed';
import { PositionsTable } from '../components/PositionsTable';
import { PriceStrip } from '../components/PriceStrip';
import { SessionPnl } from '../components/SessionPnl';
import { StrategyMatrix } from '../components/StrategyMatrix';
import { TradeTape } from '../components/TradeTape';

type State = 'loading' | 'ready' | 'empty' | 'error';

interface Resource<T> {
  state: State;
  data: T | null;
  error: string | null;
}

function resourceLiteral<T>(state: State, data: T | null, error: string | null = null): {
  state: State;
  data: T | null;
  error: string | null;
} {
  return { state, data, error };
}

const PENDING = <T,>(): Resource<T> => ({ state: 'loading', data: null, error: null });

export interface DeskPageProps {
  activeBook: Book;
  socketStatus: ConnectionStatus;
}

/**
 * Desk — the density benchmark.
 *
 * At 1920×1080 with 100% scaling all nine panels must be visible with NO page scroll
 * (the shell owns the viewport and `.desk-grid` pins explicit rows). At ≤480px the grid
 * becomes a single reordered column: chart → positions → session PnL → feeds.
 *
 * This page owns ALL fetching and channel subscriptions; every panel is presentational.
 * The session curve and the sample-gated statistics come from `GET /api/performance`
 * (contract §7) — `/api/status` only carries the book totals.
 */
export function DeskPage({ activeBook, socketStatus }: DeskPageProps) {
  const { state: store, dispatch } = useStore();
  const [symbol, setSymbol] = useState('BTCUSDT');
  const [timeframe, setTimeframe] = useState('15m');
  const [positionsFilter, setPositionsFilter] = useState<Book | 'ALL'>('ALL');

  const [strip, setStrip] = useState<Resource<MarketStripResponse>>(() => PENDING<MarketStripResponse>());
  const [chart, setChart] = useState<Resource<ChartResponse>>(() => PENDING<ChartResponse>());
  const [depth, setDepth] = useState<Resource<DepthResponse>>(() => PENDING<DepthResponse>());
  const [tape, setTape] = useState<Resource<TapeResponse>>(() => PENDING<TapeResponse>());
  const [matrix, setMatrix] = useState<Resource<StrategyMatrixRow[]>>(() => PENDING<StrategyMatrixRow[]>());
  const [fills, setFills] = useState<Resource<FillRow[]>>(() => PENDING<FillRow[]>());
  const [execution, setExecution] = useState<Resource<ExecutionEvent[]>>(() => PENDING<ExecutionEvent[]>());
  const [positions, setPositions] = useState<Resource<PositionsResponse>>(() => PENDING<PositionsResponse>());
  const [perf, setPerf] = useState<Resource<PerformanceResponse>>(() => PENDING<PerformanceResponse>());

  const [selectedPosition, setSelectedPosition] = useState<PositionRow | null>(null);
  const [liveRegime, setLiveRegime] = useState<Regime | null>(null);
  const [execNewestAt, setExecNewestAt] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);

  /* ---- fetchers ---------------------------------------------------- */

  const loadStrip = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.marketStrip(signal);
      setStrip(() => resourceLiteral(data.items.length === 0 ? 'empty' : 'ready', data));
    } catch (e) {
      if (!signal?.aborted) setStrip(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadMatrix = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.strategyMatrix(signal);
      setMatrix(() => resourceLiteral(data.rows.length === 0 ? 'empty' : 'ready', data.rows));
    } catch (e) {
      if (!signal?.aborted) setMatrix(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadExecution = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.executionFeed(60, signal);
      setExecution(() => resourceLiteral(data.events.length === 0 ? 'empty' : 'ready', data.events));
      setExecNewestAt(data.events[0]?.ts ? Date.parse(data.events[0].ts) : null);
    } catch (e) {
      if (!signal?.aborted) setExecution(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadPositions = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.positions('ALL', true, signal);
      setPositions(() => resourceLiteral(data.positions.length === 0 ? 'empty' : 'ready', data));
    } catch (e) {
      if (!signal?.aborted) setPositions(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadFills = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.fills(undefined, 24, signal);
      setFills(() => resourceLiteral(data.fills.length === 0 ? 'empty' : 'ready', data.fills));
    } catch (e) {
      if (!signal?.aborted) setFills(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadPerf = useCallback(async (signal?: AbortSignal) => {
    try {
      const data = await api.performance('today', signal);
      const empty = data.books.length === 0 && data.series.equity.length === 0;
      setPerf(() => resourceLiteral(empty ? 'empty' : 'ready', data));
    } catch (e) {
      if (!signal?.aborted) setPerf(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadChart = useCallback(async (sym: string, tf: string, signal?: AbortSignal) => {
    setChart((prev) => ({ state: 'loading', data: prev.data, error: null }));
    try {
      const data = await api.chart(sym, tf, 500, signal);
      setChart(() => resourceLiteral(data.candles.length === 0 ? 'empty' : 'ready', data));
      setLiveRegime(data.regime);
    } catch (e) {
      if (!signal?.aborted) setChart(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  // Scroll-back: fetch the page of candles before the oldest one on screen and prepend it.
  const olderState = useRef({ loading: false, done: false, retryAt: 0 });
  const chartRef = useRef(chart);
  chartRef.current = chart;
  useEffect(() => {
    olderState.current = { loading: false, done: false, retryAt: 0 };
  }, [symbol, timeframe]);

  const loadOlderCandles = useCallback(async () => {
    const st = olderState.current;
    const current = chartRef.current.data;
    if (st.loading || st.done || !current || current.candles.length === 0) return;
    if (Date.now() < st.retryAt) return;
    st.loading = true;
    const reqSymbol = symbol;
    const reqTf = timeframe;
    try {
      const oldest = new Date(current.candles[0].time).toISOString();
      const page = await api.chart(reqSymbol, reqTf, 500, undefined, oldest);
      // Ignore the answer if the symbol/timeframe changed while it was in flight.
      if (olderState.current !== st) return;
      const firstMs = Date.parse(current.candles[0].time);
      setChart((prev) => {
        if (!prev.data || prev.data.symbol !== reqSymbol || prev.data.timeframe !== reqTf) return prev;
        const have = Date.parse(prev.data.candles[0].time);
        const older = page.candles.filter((c) => Date.parse(c.time) < have);
        if (older.length === 0) return prev;
        return { ...prev, data: { ...prev.data, candles: [...older, ...prev.data.candles] } };
      });
      const gotNew = page.candles.some((c) => Date.parse(c.time) < firstMs);
      if (page.has_more === false || (!gotNew && page.has_more === undefined)) {
        st.done = true; // exchange has nothing earlier
      } else if (!gotNew) {
        st.retryAt = Date.now() + 5000; // transient failure: back off instead of hammering
      }
    } catch {
      st.retryAt = Date.now() + 5000;
    } finally {
      st.loading = false;
    }
  }, [symbol, timeframe]);

  const loadDepth = useCallback(async (sym: string, signal?: AbortSignal) => {
    try {
      const data = await api.depth(sym, 20, signal);
      setDepth(() => resourceLiteral(data.bids.length === 0 && data.asks.length === 0 ? 'empty' : 'ready', data));
    } catch (e) {
      if (!signal?.aborted) setDepth(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  const loadTape = useCallback(async (sym: string, signal?: AbortSignal) => {
    try {
      const data = await api.tape(sym, 60, signal);
      setTape(() => resourceLiteral(data.prints.length === 0 ? 'empty' : 'ready', data));
    } catch (e) {
      if (!signal?.aborted) setTape(() => resourceLiteral('error', null, errorMessage(e)));
    }
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    void loadStrip(ac.signal);
    void loadMatrix(ac.signal);
    void loadExecution(ac.signal);
    void loadPositions(ac.signal);
    void loadFills(ac.signal);
    void loadPerf(ac.signal);
    return () => ac.abort();
  }, [loadStrip, loadMatrix, loadExecution, loadPositions, loadFills, loadPerf]);

  useEffect(() => {
    const ac = new AbortController();
    void loadChart(symbol, timeframe, ac.signal);
    void loadDepth(symbol, ac.signal);
    void loadTape(symbol, ac.signal);
    return () => ac.abort();
  }, [symbol, timeframe, loadChart, loadDepth, loadTape]);

  /* ---- live channels (chart / depth / tape per contract §9) -------- */

  useLiveChannel(`depth:${symbol}`, (frame) => {
    if (frame.type !== 'depth') return;
    const data = frame.data;
    setDepth(() => resourceLiteral(data.bids.length === 0 && data.asks.length === 0 ? 'empty' : 'ready', data));
  });

  useLiveChannel(`tape:${symbol}`, (frame) => {
    if (frame.type !== 'tape') return;
    const data = frame.data;
    setTape(() => resourceLiteral(data.prints.length === 0 ? 'empty' : 'ready', data));
  });

  useLiveChannel(`chart:${symbol}:${timeframe}`, (frame) => {
    if (frame.type !== 'chart') return;
    if (frame.data.regime) setLiveRegime(frame.data.regime);
    setChart((prev) =>
      prev.data
        ? {
            ...prev,
            data: {
              ...prev.data,
              regime: frame.data.regime ?? prev.data.regime,
              plan: frame.data.plan ?? prev.data.plan,
              markers: frame.data.markers ?? prev.data.markers,
              headline: frame.data.headline ?? prev.data.headline,
              quality: frame.data.quality ?? prev.data.quality,
            },
          }
        : prev,
    );
  });

  /* ---- mirror shell-channel data into the panels ------------------- */

  useEffect(() => {
    if (!store.execution.length) return;
    setExecution(() => resourceLiteral('ready', store.execution));
    setExecNewestAt(store.execution[0]?.ts ? Date.parse(store.execution[0].ts) : null);
  }, [store.execution]);

  useEffect(() => {
    const live = store.positions;
    if (!live) return;
    setPositions(() => resourceLiteral(live.positions.length === 0 ? 'empty' : 'ready', live));
  }, [store.positions]);

  useEffect(() => {
    if (!store.fills.length) return;
    setFills(() => resourceLiteral('ready', store.fills));
  }, [store.fills]);

  useEffect(() => {
    const live = store.strip;
    if (!live) return;
    setStrip(() => resourceLiteral(live.items.length === 0 ? 'empty' : 'ready', live));
  }, [store.strip]);

  // Keep the shared store in sync so other pages and the shell reuse the same payload.
  useEffect(() => {
    if (strip.data) dispatch({ type: 'strip/loaded', strip: strip.data });
  }, [strip.data, dispatch]);

  useEffect(() => {
    dispatch({ type: 'live/markStale', now, ceilingMs: 15_000 });
  }, [now, dispatch]);

  /* ---- derived ----------------------------------------------------- */

  const socketDown = socketStatus === 'closed' || socketStatus === 'error';

  /**
   * A panel is stale when either its own payload quality says so, or the socket is down,
   * or the shell's status payload reports the relevant feed stale. `forceStale` is the
   * OR of those, so the server's `quality.stale = true` is never overridden by a fresh
   * client clock.
   */
  const feeds = store.status?.feeds;
  const marketStale = socketDown || feeds?.market?.stale === true || feeds?.public?.stale === true;
  const privateStale = socketDown || feeds?.private?.stale === true;
  const restStale = socketDown || feeds?.rest?.stale === true;

  const chartQuality: DataQuality | null = chart.data?.quality ?? null;
  const depthQuality: DataQuality | null = depth.data?.quality ?? null;
  const tapeQuality: DataQuality | null = tape.data?.quality ?? null;
  const stripQuality: DataQuality | null = strip.data
    ? {
        as_of: strip.data.as_of,
        age_seconds: Math.max(0, (now - Date.parse(strip.data.as_of)) / 1000),
        stale: strip.data.items.some((i) => i.quality.stale),
      }
    : null;

  const bookStats = useMemo(
    () => store.status?.books.find((b) => b.book === activeBook) ?? null,
    [store.status, activeBook],
  );

  const perfBook = useMemo(
    () => perf.data?.books.find((b) => b.book === activeBook) ?? null,
    [perf.data, activeBook],
  );

  /** Intraday equity curve for the active book from `performance.series.equity`. */
  const sessionCurve = useMemo(() => {
    const series = perf.data?.series.equity ?? [];
    return series.filter((p) => p.book === activeBook).map((p) => ({ ts: p.ts, value: p.value }));
  }, [perf.data, activeBook]);

  const headline = useMemo(() => {
    if (chart.data?.headline) {
      return {
        label: chart.data.headline.label,
        value: chart.data.headline.value,
        unit: chart.data.headline.unit,
      };
    }
    if (selectedPosition) {
      return { label: `${selectedPosition.symbol} unrealized`, value: selectedPosition.unrealized_pnl, unit: 'USDT' };
    }
    if (bookStats) {
      return { label: `Session PnL ${activeBook}`, value: bookStats.day_pnl, unit: 'USDT' };
    }
    return null;
  }, [chart.data, selectedPosition, bookStats, activeBook]);

  const sessionState: State = store.status
    ? 'ready'
    : store.statusError
      ? 'error'
      : 'loading';

  return (
    <div className="desk-grid p-0.5 h-full min-h-0 max-[480px]:h-auto" data-testid="desk-grid">
      <PriceStrip
        items={strip.data?.items ?? []}
        quality={stripQuality}
        asOf={strip.data?.as_of ?? null}
        state={strip.state}
        errorText={strip.error}
        onRetry={() => void loadStrip()}
        stale={marketStale}
        selectedSymbol={symbol}
        onSelectSymbol={setSymbol}
      />

      <CandleChart
        data={chart.data}
        quality={chartQuality}
        state={chart.state}
        errorText={chart.error}
        onRetry={() => void loadChart(symbol, timeframe)}
        stale={marketStale}
        symbol={symbol}
        timeframe={timeframe}
        headline={headline}
        liveRegime={liveRegime}
        onTimeframeChange={setTimeframe}
        onLoadOlder={loadOlderCandles}
      />

      <DepthLadder
        data={depth.data}
        quality={depthQuality}
        state={depth.state}
        errorText={depth.error}
        onRetry={() => void loadDepth(symbol)}
        stale={marketStale}
        symbol={symbol}
      />

      <TradeTape
        prints={tape.data?.prints ?? []}
        quality={tapeQuality}
        state={tape.state}
        errorText={tape.error}
        onRetry={() => void loadTape(symbol)}
        stale={marketStale}
        symbol={symbol}
      />

      <StrategyMatrix
        rows={matrix.data ?? []}
        state={matrix.state}
        errorText={matrix.error}
        onRetry={() => void loadMatrix()}
        stale={restStale}
      />

      <ExecutionFeed
        events={execution.data ?? []}
        state={execution.state}
        errorText={execution.error}
        onRetry={() => void loadExecution()}
        stale={privateStale}
        newestAge={execNewestAt === null ? null : Math.max(0, (now - execNewestAt) / 1000)}
      />

      <PositionsTable
        data={positions.data}
        fills={fills.data ?? []}
        state={positions.state}
        errorText={positions.error}
        onRetry={() => void loadPositions()}
        stale={privateStale}
        activeBook={activeBook}
        bookFilter={positionsFilter}
        onBookFilterChange={setPositionsFilter}
        selectedPositionId={selectedPosition?.id ?? null}
        onSelectPosition={setSelectedPosition}
      />

      <SessionPnl
        dayPnl={bookStats?.day_pnl ?? null}
        realizedToday={bookStats?.realized_today ?? null}
        unrealized={bookStats?.unrealized ?? null}
        equity={bookStats?.equity ?? null}
        peakEquity={bookStats?.peak_equity ?? null}
        drawdownPct={bookStats?.drawdown_pct ?? null}
        equityCurve={sessionCurve}
        perf={perf.data}
        book={activeBook}
        state={sessionState}
        errorText={store.statusError ?? perf.error}
        onRetry={() => {
          void loadPerf();
          void (async () => {
            try {
              const status = await api.status();
              dispatch({ type: 'status/loaded', status });
            } catch (e) {
              dispatch({ type: 'status/error', error: errorMessage(e) });
            }
          })();
        }}
        stale={privateStale}
        closedTrades={perfBook?.trades ?? null}
        sampleSizeOk={perfBook?.sample_size_ok ?? null}
        winRate={perfBook?.win_rate ?? null}
        profitFactor={perfBook?.profit_factor ?? null}
        expectancyR={perfBook?.expectancy_r ?? null}
      />
    </div>
  );
}