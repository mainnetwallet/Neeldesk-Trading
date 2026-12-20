import type { CSSProperties, ReactNode } from 'react';
import type { DataQuality, LoadState } from '../types';
import { formatAge, isStale, qualityAge } from '../lib/time';
import { formatFixed, signClass, signOf } from '../lib/decimal';

/* ------------------------------------------------------------------ */
/* Panel                                                               */
/* ------------------------------------------------------------------ */

export interface PanelProps {
  title: string;
  /** Right-aligned header content: tags, counters, actions. */
  aside?: ReactNode;
  /** Small text next to the title (e.g. symbol · timeframe). */
  subtitle?: ReactNode;
  children: ReactNode;
  /** Staleness source. When stale the panel greys out and shows the age. */
  quality?: DataQuality | null;
  /** Extra class for the grid area placement. */
  className?: string;
  /** Explicit state: `loading`, `empty`, `error`, `ready`. */
  state?: LoadState;
  /** Error text for the `error` state. */
  errorText?: string | null;
  /** Empty text for the `empty` state. */
  emptyText?: string;
  /** Retry handler rendered inside the `error` state. */
  onRetry?: () => void;
  /** Height of the body region; panels fill their grid cell by default. */
  bodyClassName?: string;
  /** Test id for e2e assertions. */
  testId?: string;
  /** Force-stale (used when the socket itself is down). */
  forceStale?: boolean;
  staleLabel?: string;
}

/**
 * The single panel frame used everywhere. It owns the four mandatory states
 * (loading / empty / error / stale) so no panel can forget one.
 */
export function Panel({
  title,
  aside,
  subtitle,
  children,
  quality,
  className = '',
  state = 'ready',
  errorText,
  emptyText = 'No data',
  onRetry,
  bodyClassName = '',
  testId,
  forceStale = false,
  staleLabel = 'stale',
}: PanelProps) {
  const stale = forceStale || isStale(quality);
  const age = quality ? qualityAge(quality) : null;

  return (
    <section
      className={`panel ${className}`}
      data-testid={testId}
      data-state={state}
      data-stale={stale ? 'true' : 'false'}
      aria-label={title}
    >
      <header className="panel-head">
        <div className="flex items-baseline gap-2 min-w-0">
          <h2 className="label m-0 shrink-0">{title}</h2>
          {subtitle ? <span className="label-b truncate text-ink3">{subtitle}</span> : null}
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {stale && state === 'ready' ? (
            <span className="tag tag-warn" title={`Last update ${age === null ? 'unknown' : formatAge(age)} ago`}>
              {staleLabel}
              {age !== null && Number.isFinite(age) ? ` ${formatAge(age)}` : ''}
            </span>
          ) : null}
          {aside}
        </div>
      </header>
      <div className={`panel-body ${stale ? 'panel-stale' : ''} ${bodyClassName}`}>
        {state === 'loading' ? (
          <LoadingState />
        ) : state === 'error' ? (
          <ErrorState label={errorText ?? 'Request failed'} onRetry={onRetry} />
        ) : state === 'empty' ? (
          <EmptyState label={emptyText} />
        ) : (
          children
        )}
      </div>
      {/* Stale panels announce their age to screen readers too. */}
      {stale ? (
        <span className="sr-only" role="status">
          {title} is stale. Last update {age === null ? 'unknown' : formatAge(age)} ago.
        </span>
      ) : null}
    </section>
  );
}

/* ------------------------------------------------------------------ */
/* State blocks                                                        */
/* ------------------------------------------------------------------ */

export function LoadingState({ label = 'Loading' }: { label?: string }) {
  return (
    <div className="state-block" role="status" aria-live="polite">
      <span className="skeleton px-3 py-1" aria-hidden="true">
        {label}
      </span>
      <span className="sr-only">{label}</span>
    </div>
  );
}

export function EmptyState({ label = 'No data' }: { label?: string }) {
  return (
    <div className="state-block" role="status">
      {label}
    </div>
  );
}

export function ErrorState({ label, onRetry }: { label: string; onRetry?: () => void }) {
  return (
    <div className="state-block state-error" role="alert">
      <span className="truncate max-w-full">{label}</span>
      {onRetry ? (
        <button type="button" className="btn ml-2 shrink-0" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </div>
  );
}

/** Renders the correct state block for a resource, or `children` when ready. */
export function StateGate({
  state,
  error,
  empty,
  onRetry,
  children,
}: {
  state: LoadState;
  error?: string | null;
  empty?: boolean;
  onRetry?: () => void;
  children: ReactNode;
}) {
  if (state === 'loading') return <LoadingState />;
  if (state === 'error') return <ErrorState label={error ?? 'Request failed'} onRetry={onRetry} />;
  if (state === 'empty' || empty) return <EmptyState />;
  return <>{children}</>;
}

/* ------------------------------------------------------------------ */
/* Numbers                                                             */
/* ------------------------------------------------------------------ */

/** A plain money figure. No animation, glow, pulse or celebration — by design. */
export function Money({
  value,
  dp,
  signed = false,
  className = '',
  title,
  testId,
}: {
  value: string | null | undefined;
  dp?: number;
  signed?: boolean;
  className?: string;
  title?: string;
  testId?: string;
}) {
  const kind = signOf(value);
  const text = formatFixed(value, { dp: dp ?? 2, signed });
  return (
    <span className={`num ${signed ? signClass(kind) : ''} ${className}`} title={title} data-testid={testId}>
      {text}
    </span>
  );
}

/** Colour class for a decimal-typed value. */
export function signedClass(value: string | null | undefined): string {
  return signClass(signOf(value));
}

export function signedClassNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return 'text-ink3';
  if (value === 0) return 'text-ink2';
  return value > 0 ? 'text-long' : 'text-short';
}

/* ------------------------------------------------------------------ */
/* Tags                                                               */
/* ------------------------------------------------------------------ */

export function Tag({ children, kind = 'neutral', title }: { children: ReactNode; kind?: 'paper' | 'live' | 'long' | 'short' | 'warn' | 'neutral'; title?: string }) {
  return (
    <span className={`tag tag-${kind}`} title={title}>
      {children}
    </span>
  );
}

export function SideTag({ side }: { side: 'LONG' | 'SHORT' }) {
  return <span className={`tag ${side === 'LONG' ? 'tag-long' : 'tag-short'}`}>{side}</span>;
}

export function BookTag({ book }: { book: 'PAPER' | 'LIVE' }) {
  return <span className={`tag ${book === 'LIVE' ? 'tag-live' : 'tag-paper'}`}>{book}</span>;
}

/* ------------------------------------------------------------------ */
/* Mini sparkline (SVG, dependency-free)                               */
/* ------------------------------------------------------------------ */

export interface SparklineProps {
  values: number[];
  width?: number;
  height?: number;
  /** Colour follows the last value's sign when true. */
  autoColor?: boolean;
  stroke?: string;
  fill?: boolean;
  ariaLabel?: string;
}

/**
 * Tiny inline SVG sparkline. Deliberately static — no animation — and it never
 * carries a glow/pulse class, per the "no celebratory animation on profit" rule.
 */
export function Sparkline({
  values,
  width = 72,
  height = 16,
  autoColor = true,
  stroke,
  fill = false,
  ariaLabel,
}: SparklineProps) {
  if (!values || values.length === 0) {
    return <span className="label-b text-ink3">—</span>;
  }
  if (values.length === 1) {
    const only = values[0];
    return (
      <svg width={width} height={height} className="spark" aria-label={ariaLabel ?? 'sparkline'} role="img">
        <line x1={0} y1={height / 2} x2={width} y2={height / 2} stroke="var(--nd-text-muted)" strokeWidth={1} />
        <title>{`single value ${only}`}</title>
      </svg>
    );
  }

  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const stepX = width / (values.length - 1);
  const points = values.map((v, i) => {
    const x = i * stepX;
    const y = height - ((v - min) / span) * (height - 2) - 1;
    return `${x.toFixed(2)},${y.toFixed(2)}`;
  });
  const last = values[values.length - 1];
  const colour = stroke ?? (autoColor ? (last >= 0 ? 'var(--nd-long)' : 'var(--nd-short)') : 'var(--nd-accent)');
  const path = `M ${points.join(' L ')}`;
  const area = `${path} L ${width},${height} L 0,${height} Z`;

  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      className="spark"
      role="img"
      aria-label={ariaLabel ?? `sparkline, last value ${last}`}
      preserveAspectRatio="none"
    >
      {fill ? <path d={area} fill={colour} opacity={0.14} /> : null}
      <path d={path} fill="none" stroke={colour} strokeWidth={1.2} strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

/* ------------------------------------------------------------------ */
/* Bars                                                                */
/* ------------------------------------------------------------------ */

export function Bar({
  ratio,
  color = 'var(--nd-accent)',
  height = 6,
  title,
}: {
  ratio: number;
  color?: string;
  height?: number;
  title?: string;
}) {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0));
  const style: CSSProperties = { width: `${(clamped * 100).toFixed(2)}%`, background: color, height };
  return (
    <span className="bar-track" style={{ height }} title={title ?? `${(clamped * 100).toFixed(1)}%`}>
      <span className="bar-fill" style={style} />
    </span>
  );
}

/** Bid/ask cumulative bar used by the depth ladder. */
export function DepthBar({ ratio, side }: { ratio: number; side: 'bid' | 'ask' }) {
  const clamped = Math.max(0, Math.min(1, Number.isFinite(ratio) ? ratio : 0));
  return (
    <span
      className="bar-fill"
      style={{
        width: `${(clamped * 100).toFixed(2)}%`,
        background: side === 'bid' ? 'color-mix(in srgb, var(--nd-long) 26%, transparent)' : 'color-mix(in srgb, var(--nd-short) 26%, transparent)',
      }}
    />
  );
}

/* ------------------------------------------------------------------ */
/* Key/value rows                                                      */
/* ------------------------------------------------------------------ */

export function KV({
  k,
  children,
  title,
}: {
  k: string;
  children: ReactNode;
  title?: string;
}) {
  return (
    <div className="flex items-baseline justify-between gap-2 min-w-0" title={title}>
      <span className="label shrink-0">{k}</span>
      <span className="num text-[11px] truncate">{children}</span>
    </div>
  );
}

/** A dense metric block: label on top, big-ish plain number below. */
export function Metric({
  label,
  children,
  className = '',
  title,
  testId,
}: {
  label: string;
  children: ReactNode;
  className?: string;
  title?: string;
  testId?: string;
}) {
  return (
    <div className={`flex flex-col gap-0.5 min-w-0 ${className}`} title={title}>
      <span className="label">{label}</span>
      <span className="num text-num leading-tight truncate" data-testid={testId}>
        {children}
      </span>
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Connection dot                                                      */
/* ------------------------------------------------------------------ */

export function StatusDot({
  ok,
  stale,
  label,
  title,
}: {
  ok: boolean;
  stale?: boolean;
  label: string;
  title?: string;
}) {
  const colour = stale ? 'var(--nd-warning)' : ok ? 'var(--nd-long)' : 'var(--nd-short)';
  return (
    <span className="inline-flex items-center gap-1" title={title ?? `${label}: ${ok ? 'connected' : 'disconnected'}`}>
      <span
        aria-hidden="true"
        style={{ width: 6, height: 6, borderRadius: 1, background: colour, display: 'inline-block', flex: '0 0 auto' }}
      />
      <span className="label-b">{label}</span>
      <span className="sr-only">
        {label} {stale ? 'stale' : ok ? 'connected' : 'disconnected'}
      </span>
    </span>
  );
}