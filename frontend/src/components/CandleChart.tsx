import { useEffect, useMemo, useRef, useState } from 'react';
import {
  CandlestickSeries,
  LineSeries,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
  CrosshairMode,
} from 'lightweight-charts';
import type { ChartResponse, DataQuality, MarkerType, Regime } from '../types';
import { formatFixed, formatPrice } from '../lib/decimal';
import { Panel, Tag } from './primitives';

/**
 * Panel 2 — the large candle chart.
 *
 * lightweight-charts **v5** API: series are created with `chart.addSeries(CandlestickSeries, …)`
 * (v4's `chart.addCandlestickSeries()` was removed) and markers are attached with the
 * `createSeriesMarkers` plugin (`series.setMarkers()` no longer exists in v5).
 */

const REGIME_KIND: Record<Regime, 'long' | 'short' | 'warn' | 'neutral'> = {
  TREND_UP: 'long',
  TREND_DOWN: 'short',
  RANGE: 'neutral',
  SQUEEZE: 'warn',
  SHOCK: 'warn',
};

/** ISO-8601 → lightweight-charts UTCTimestamp (seconds). */
export function toChartTime(iso: string): UTCTimestamp {
  const ms = Date.parse(iso);
  return Math.floor((Number.isNaN(ms) ? 0 : ms) / 1000) as UTCTimestamp;
}

/** ISO-8601 → the `yyyy-mm-dd` business-day form used by daily charts. */
export function toBusinessDay(iso: string): string {
  return iso.slice(0, 10);
}

const MARKER_STYLE: Record<MarkerType, { color: string; shape: 'arrowUp' | 'arrowDown' | 'circle' | 'square'; position: 'aboveBar' | 'belowBar' }> = {
  ENTRY: { color: '#3b82f6', shape: 'arrowUp', position: 'belowBar' },
  EXIT: { color: '#8b949e', shape: 'circle', position: 'aboveBar' },
  STOP: { color: '#ef5350', shape: 'square', position: 'aboveBar' },
  TARGET: { color: '#26a69a', shape: 'circle', position: 'aboveBar' },
};

export interface CandleChartProps {
  data: ChartResponse | null;
  quality: DataQuality | null;
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  symbol: string;
  timeframe: string;
  /** ONE large plain headline number for the selected trade or the day. */
  headline: { label: string; value: string; unit: string } | null;
  /** Live regime override pushed by the `chart:` channel. */
  liveRegime?: Regime | null;
  onTimeframeChange: (timeframe: string) => void;
  /** Called when the user scrolls near the oldest loaded candle; should prepend older history. */
  onLoadOlder?: () => void;
  heightClass?: string;
}

const TIMEFRAMES = ['1m', '5m', '15m', '1h', '4h', '1d'];

/** Pixels per candle on every timeframe — a standard candle size, whatever the history length. */
const DEFAULT_BAR_SPACING = 8;

export function CandleChart({
  data,
  quality,
  state,
  errorText,
  onRetry,
  stale,
  symbol,
  timeframe,
  headline,
  liveRegime,
  onTimeframeChange,
  onLoadOlder,
  heightClass = 'h-full',
}: CandleChartProps) {
  // The chart host is a callback ref held in state: the Panel only renders children once
  // it leaves the `loading` state, so a plain `useRef` would still be null when the
  // creation effect first ran and the chart would never be created.
  const [container, setContainer] = useState<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const ema20Ref = useRef<ISeriesApi<'Line'> | null>(null);
  const ema50Ref = useRef<ISeriesApi<'Line'> | null>(null);
  const vwapRef = useRef<ISeriesApi<'Line'> | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);
  // Scroll-back bookkeeping: the callback lives in a ref so the chart is created only once.
  const onLoadOlderRef = useRef(onLoadOlder);
  onLoadOlderRef.current = onLoadOlder;
  const viewKeyRef = useRef<string | null>(null);
  const firstTimeRef = useRef<number | null>(null);

  // Create the chart once the host exists; every data change updates series in place.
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
      grid: {
        vertLines: { color: 'rgba(31, 38, 48, 0.55)' },
        horzLines: { color: 'rgba(31, 38, 48, 0.55)' },
      },
      rightPriceScale: { borderColor: '#1f2630', scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: {
        borderColor: '#1f2630',
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 3,
        barSpacing: DEFAULT_BAR_SPACING,
        minBarSpacing: 1.5,
      },
      crosshair: { mode: CrosshairMode.Normal },
      handleScale: { axisPressedMouseMove: true },
      localization: {
        priceFormatter: (p: number) => formatFixed(String(p), { dp: p >= 1000 ? 1 : p >= 1 ? 2 : 5 }),
      },
    });

    const candles = chart.addSeries(CandlestickSeries, {
      upColor: '#26a69a',
      downColor: '#ef5350',
      borderUpColor: '#26a69a',
      borderDownColor: '#ef5350',
      wickUpColor: '#26a69a',
      wickDownColor: '#ef5350',
      priceLineVisible: false,
      lastValueVisible: true,
    });

    const mkLine = (color: string, width: 1 | 2, style: 0 | 1 | 2 | 3 = 0) =>
      chart.addSeries(LineSeries, {
        color,
        lineWidth: width,
        lineStyle: style,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
      });

    ema20Ref.current = mkLine('#3b82f6', 1);
    ema50Ref.current = mkLine('#f59e0b', 1);
    vwapRef.current = mkLine('#8b5cf6', 1, 2);

    chartRef.current = chart;
    candleRef.current = candles;

    // Near the left edge → ask for older candles.
    const onRange = (range: { from: number; to: number } | null) => {
      if (range && range.from < 15) onLoadOlderRef.current?.();
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(onRange);

    return () => {
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onRange);
      viewKeyRef.current = null;
      firstTimeRef.current = null;
      priceLinesRef.current = [];
      markersRef.current = null;
      chartRef.current = null;
      candleRef.current = null;
      ema20Ref.current = null;
      ema50Ref.current = null;
      vwapRef.current = null;
      chart.remove();
    };
  }, [container]);

  // Push data whenever the payload changes.
  useEffect(() => {
    const chart = chartRef.current;
    const candles = candleRef.current;
    if (!chart || !candles || !data) return;

    const timeScale = chart.timeScale();
    const viewKey = `${data.symbol}:${data.timeframe}`;
    const isNewView = viewKeyRef.current !== viewKey;
    const prevRange = isNewView ? null : timeScale.getVisibleLogicalRange();
    const points = data.candles.map((c) => ({
      time: toChartTime(c.time),
      open: Number(c.open),
      high: Number(c.high),
      low: Number(c.low),
      close: Number(c.close),
    }));
    // How many candles were prepended (older history loaded) since the last push.
    const prevFirst = firstTimeRef.current;
    const prepended = isNewView || prevFirst === null ? 0 : points.filter((p) => p.time < prevFirst).length;
    candles.setData(points);
    viewKeyRef.current = viewKey;
    firstTimeRef.current = points.length ? points[0].time : null;

    const line = (series: ISeriesApi<'Line'> | null, points: { time: string; value: string }[] | undefined) => {
      if (!series) return;
      series.setData((points ?? []).map((p) => ({ time: toChartTime(p.time), value: Number(p.value) })));
    };
    line(ema20Ref.current, data.overlays.ema20);
    line(ema50Ref.current, data.overlays.ema50);
    line(vwapRef.current, data.overlays.vwap);

    // Markers via the v5 plugin.
    if (markersRef.current) {
      markersRef.current.setMarkers([]);
    }
    const markers: SeriesMarker<Time>[] = data.markers.map((m) => {
      const style = MARKER_STYLE[m.type];
      const sideAdjusted =
        m.side === 'SHORT'
          ? { ...style, position: (style.position === 'belowBar' ? 'aboveBar' : 'belowBar') as 'aboveBar' | 'belowBar', shape: (style.shape === 'arrowUp' ? 'arrowDown' : style.shape) as 'arrowUp' | 'arrowDown' | 'circle' | 'square' }
          : style;
      return {
        time: toChartTime(m.time),
        position: sideAdjusted.position,
        shape: sideAdjusted.shape,
        color: sideAdjusted.color,
        text: m.label,
        size: 1,
      };
    });
    if (!markersRef.current) {
      markersRef.current = createSeriesMarkers(candles, markers);
    } else {
      markersRef.current.setMarkers(markers);
    }

    // Entry-zone shading, stop and target price lines.
    priceLinesRef.current.forEach((pl) => {
      try {
        candles.removePriceLine(pl);
      } catch {
        /* series already reset */
      }
    });
    priceLinesRef.current = [];

    const plan = data.plan;
    if (plan) {
      const [zMin, zMax] = plan.entry_zone;
      const zoneColor = plan.direction === 'LONG' ? 'rgba(59,130,246,0.55)' : 'rgba(139,92,246,0.55)';
      priceLinesRef.current.push(
        candles.createPriceLine({
          price: Number(zMax),
          color: zoneColor,
          lineWidth: 1,
          lineStyle: 0,
          axisLabelVisible: true,
          title: 'entry zone',
        }),
        candles.createPriceLine({
          price: Number(zMin),
          color: zoneColor,
          lineWidth: 1,
          lineStyle: 0,
          axisLabelVisible: true,
          title: '',
        }),
        candles.createPriceLine({
          price: Number(plan.stop_loss),
          color: '#ef5350',
          lineWidth: 1,
          lineStyle: 2,
          axisLabelVisible: true,
          title: `stop ${formatPrice(plan.stop_loss)}`,
        }),
      );
      plan.take_profits.forEach((tp) => {
        priceLinesRef.current.push(
          candles.createPriceLine({
            price: Number(tp.price),
            color: '#26a69a',
            lineWidth: 1,
            lineStyle: 2,
            axisLabelVisible: true,
            title: `+${tp.r}R`,
          }),
        );
      });
      priceLinesRef.current.push(
        candles.createPriceLine({
          price: Number(plan.trigger.price),
          color: '#8b949e',
          lineWidth: 1,
          lineStyle: 1,
          axisLabelVisible: false,
          title: `trigger ${plan.trigger.type}`,
        }),
      );
    }

    if (isNewView) {
      // Reset to the standard candle size, latest candle on the right — only when the
      // symbol/timeframe changes, not on every live frame or history page. (fitContent would
      // blow a short history up into a few giant candles.)
      timeScale.applyOptions({ barSpacing: DEFAULT_BAR_SPACING });
      timeScale.scrollToRealTime();
    } else if (prevRange && prepended > 0) {
      // Older candles went in on the left: shift the window so the view doesn't jump.
      timeScale.setVisibleLogicalRange({ from: prevRange.from + prepended, to: prevRange.to + prepended });
    }
  }, [data, container]);

  const regime = liveRegime ?? data?.regime ?? null;
  const lastCandle = data?.candles.length ? data.candles[data.candles.length - 1] : null;

  const headlineNode = useMemo(() => {
    if (!headline) return null;
    return (
      <span className="flex items-baseline gap-2" data-testid="chart-headline">
        <span className="label">{headline.label}</span>
        {/* Plain text. No glow, pulse or celebration class — asserted by unit test. */}
        <span className="num text-hero text-ink" data-testid="headline-pnl" data-plain-number="true">
          {formatFixed(headline.value, { dp: 2, signed: true })}
        </span>
        <span className="label-b">{headline.unit}</span>
      </span>
    );
  }, [headline]);

  return (
    <Panel
      title="Chart"
      data-symbol={symbol}
      subtitle={`${symbol} · ${timeframe}${lastCandle ? ` · O ${formatPrice(lastCandle.open)} H ${formatPrice(lastCandle.high)} L ${formatPrice(lastCandle.low)}` : ''}`}
      quality={quality}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No candles for this symbol/timeframe"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-chart"
      testId="panel-chart"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1.5">
          {regime ? <Tag kind={REGIME_KIND[regime]} title="4h/1h regime classifier">{regime}</Tag> : null}
          {data?.plan ? (
            <Tag kind={data.plan.direction === 'LONG' ? 'long' : 'short'} title={`plan ${data.plan.plan_id} state ${data.plan.state}`}>
              {data.plan.state} {data.plan.direction}
            </Tag>
          ) : null}
          <span className="flex items-center gap-0.5" role="group" aria-label="Chart timeframe">
            {TIMEFRAMES.map((tf) => (
              <button
                key={tf}
                type="button"
                className={`btn px-1 py-0 ${tf === timeframe ? 'btn-ok' : ''}`}
                aria-pressed={tf === timeframe}
                onClick={() => onTimeframeChange(tf)}
                data-testid={`tf-${tf}`}
              >
                {tf}
              </button>
            ))}
          </span>
        </span>
      }
    >
      <div className="flex items-center justify-between gap-3 px-2 py-1 border-b border-line shrink-0">
        {headlineNode ?? <span className="label">No headline value</span>}
        <span className="flex items-center gap-2 shrink-0">
          <span className="label-b" title="EMA20 overlay">
            <span style={{ color: '#3b82f6' }}>■</span> ema20
          </span>
          <span className="label-b" title="EMA50 overlay">
            <span style={{ color: '#f59e0b' }}>■</span> ema50
          </span>
          <span className="label-b" title="VWAP overlay">
            <span style={{ color: '#8b5cf6' }}>■</span> vwap
          </span>
        </span>
      </div>
      {/* The chart container must never dictate the page width: `min-w-0` lets the
          lightweight-charts canvas shrink to its flex/grid cell on narrow screens. */}
      <div ref={setContainer} className={`${heightClass} min-h-0 w-full min-w-0 overflow-hidden`} data-testid="chart-canvas" />
    </Panel>
  );
}