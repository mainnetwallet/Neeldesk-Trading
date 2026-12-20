import type { ExecutionEvent, ExecutionKind } from '../types';
import { formatPrice, formatQty } from '../lib/decimal';
import { formatClock, formatAge } from '../lib/time';
import { Panel } from './primitives';

export interface ExecutionFeedProps {
  events: ExecutionEvent[];
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  /** Age of the newest event in seconds, supplied by the page's live channel. */
  newestAge?: number | null;
}

const KIND_COLOR: Record<ExecutionKind, string> = {
  FILL: 'var(--nd-accent)',
  ORDER: 'var(--nd-text-secondary)',
  CANCEL: 'var(--nd-text-muted)',
  REJECT: 'var(--nd-short)',
  ALGO: 'var(--nd-paper)',
};

const STATUS_COLOR: Record<string, string> = {
  FILLED: 'var(--nd-long)',
  PARTIALLY_FILLED: 'var(--nd-warning)',
  NEW: 'var(--nd-text-secondary)',
  CANCELED: 'var(--nd-text-muted)',
  EXPIRED: 'var(--nd-text-muted)',
  REJECTED: 'var(--nd-short)',
};

/** Panel 6 — live execution feed: time, side, size, price, status. */
export function ExecutionFeed({
  events,
  state,
  errorText,
  onRetry,
  stale,
  newestAge,
}: ExecutionFeedProps) {
  const counts = events.reduce<Record<string, number>>((acc, e) => {
    acc[e.kind] = (acc[e.kind] ?? 0) + 1;
    return acc;
  }, {});

  return (
    <Panel
      title="Execution"
      subtitle="orders · fills · algo"
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No execution events"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-exec"
      testId="panel-exec"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1.5">
          <span className="label-b" title="events by kind">
            {Object.entries(counts)
              .map(([k, v]) => `${k[0]}${v}`)
              .join(' ')}
          </span>
          <span className="label-b" title="Newest event age">
            {newestAge === null || newestAge === undefined ? 'n/a' : formatAge(newestAge)}
          </span>
        </span>
      }
    >
      <div className="flex items-center justify-between px-2 py-0.5 border-b border-line shrink-0">
        <span className="label w-[54px]">time</span>
        <span className="label w-[30px]">book</span>
        <span className="label w-[44px]">kind</span>
        <span className="label w-[38px]">side</span>
        <span className="label flex-1 text-right">size</span>
        <span className="label flex-1 text-right">price</span>
        <span className="label w-[74px] text-right">status</span>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto panel-scroll" data-testid="exec-rows">
        {events.map((event, i) => (
          <div
            key={`${event.ts}-${i}`}
            className="flex items-center justify-between px-2 hover:bg-[var(--nd-hover)]"
            style={{ height: 15 }}
            data-testid="exec-row"
            title={event.text}
          >
            <span className="label-b w-[54px]">{formatClock(event.ts)}</span>
            <span className="label-b w-[30px]" style={{ color: event.book === 'LIVE' ? 'var(--nd-live)' : 'var(--nd-paper)' }}>
              {event.book === 'LIVE' ? 'LIV' : 'PPR'}
            </span>
            <span className="label-b w-[44px]" style={{ color: KIND_COLOR[event.kind] ?? 'var(--nd-text-secondary)' }}>
              {event.kind}
            </span>
            <span
              className="label-b w-[38px]"
              style={{ color: event.side === 'BUY' ? 'var(--nd-long)' : 'var(--nd-short)' }}
            >
              {event.side}
            </span>
            <span className="num text-[11px] flex-1 text-right">{formatQty(event.qty, 4)}</span>
            <span className="num text-[11px] flex-1 text-right">{event.price ? formatPrice(event.price) : 'mkt'}</span>
            <span
              className="label-b w-[74px] text-right"
              style={{ color: STATUS_COLOR[event.status] ?? 'var(--nd-text-secondary)' }}
            >
              {event.status}
            </span>
          </div>
        ))}
      </div>
    </Panel>
  );
}