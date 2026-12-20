import type { DataQuality, DepthResponse } from '../types';
import { formatFixed, formatPrice, formatQty } from '../lib/decimal';
import { formatAge, qualityAge } from '../lib/time';
import { DepthBar, Panel } from './primitives';

export interface DepthLadderProps {
  data: DepthResponse | null;
  quality: DataQuality | null;
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  symbol: string;
  /** Number of levels per side to render. */
  levels?: number;
}

/**
 * Panel 3 — depth ladder: bids/asks with cumulative totals, inline bars and a spread header.
 * Rows align on a fixed grid so price/size/total columns line up across both sides.
 */
export function DepthLadder({
  data,
  quality,
  state,
  errorText,
  onRetry,
  stale,
  symbol,
  levels = 12,
}: DepthLadderProps) {
  const now = Date.now();
  const bids = data?.bids.slice(0, levels) ?? [];
  const asks = data?.asks.slice(0, levels) ?? [];
  const maxTotal = Math.max(
    0.0001,
    ...bids.map((b) => Number(b.total)),
    ...asks.map((a) => Number(a.total)),
  );
  const mid =
    bids.length > 0 && asks.length > 0
      ? formatPrice(String((Number(bids[0].price) + Number(asks[0].price)) / 2))
      : 'n/a';

  return (
    <Panel
      title="Depth"
      subtitle={`${symbol}${data ? ` · mid ${mid}` : ''}`}
      quality={quality}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No order-book snapshot"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-depth"
      testId="panel-depth"
      bodyClassName="flex flex-col"
      aside={
        data ? (
          <span className="flex items-center gap-1.5">
            <span className="num text-[11px] text-ink2" title="Spread">
              spread {formatFixed(data.spread, { dp: 2 })} ({formatFixed(String(data.spread_bps), { dp: 1 })} bps)
            </span>
            <span className="label-b" title={`Snapshot age ${formatAge(qualityAge(data.quality, now))}`}>
              {formatAge(qualityAge(data.quality, now))}
            </span>
          </span>
        ) : null
      }
    >
      <div className="flex items-center justify-between px-2 py-0.5 border-b border-line shrink-0">
        <span className="label">side</span>
        <span className="label flex-1 text-right">price</span>
        <span className="label flex-1 text-right">size</span>
        <span className="label flex-1 text-right">cum</span>
      </div>
      <div className="flex-1 min-h-0 flex flex-col justify-end overflow-hidden">
        {/* Asks: rendered worst→best so the best ask sits just above the spread. */}
        {[...asks].reverse().map((level, idx) => (
          <div
            key={`ask-${level.price}-${idx}`}
            className="relative grid items-center px-2"
            style={{ gridTemplateColumns: '34px 1fr 1fr 1fr', height: 15 }}
            data-testid="depth-ask"
          >
            <DepthBar ratio={Number(level.total) / maxTotal} side="ask" />
            <span className="label-b relative" style={{ color: 'var(--nd-short)' }}>
              ask
            </span>
            <span className="num text-[11px] text-right relative" style={{ color: 'var(--nd-short)' }}>
              {formatPrice(level.price)}
            </span>
            <span className="num text-[11px] text-right relative">{formatQty(level.qty, 4)}</span>
            <span className="num text-[11px] text-right relative text-ink2">{formatQty(level.total, 3)}</span>
          </div>
        ))}

        <div className="flex items-center justify-between px-2 py-0.5 border-y border-line bg-panel-raised shrink-0">
          <span className="label">spread</span>
          <span className="num text-[11px]" data-testid="depth-spread">
            {data ? `${formatFixed(data.spread, { dp: 2 })} / ${formatFixed(String(data.spread_bps), { dp: 1 })}bps` : 'n/a'}
          </span>
        </div>

        {bids.map((level, idx) => (
          <div
            key={`bid-${level.price}-${idx}`}
            className="relative grid items-center px-2"
            style={{ gridTemplateColumns: '34px 1fr 1fr 1fr', height: 15 }}
            data-testid="depth-bid"
          >
            <DepthBar ratio={Number(level.total) / maxTotal} side="bid" />
            <span className="label-b relative" style={{ color: 'var(--nd-long)' }}>
              bid
            </span>
            <span className="num text-[11px] text-right relative" style={{ color: 'var(--nd-long)' }}>
              {formatPrice(level.price)}
            </span>
            <span className="num text-[11px] text-right relative">{formatQty(level.qty, 4)}</span>
            <span className="num text-[11px] text-right relative text-ink2">{formatQty(level.total, 3)}</span>
          </div>
        ))}
      </div>
      <div className="flex items-center justify-between px-2 py-0.5 border-t border-line shrink-0">
        <span className="label">bid cum</span>
        <span className="num text-[10.5px] text-ink2">{bids.length ? formatQty(bids[bids.length - 1].total, 2) : 'n/a'}</span>
        <span className="label">ask cum</span>
        <span className="num text-[10.5px] text-ink2">{asks.length ? formatQty(asks[asks.length - 1].total, 2) : 'n/a'}</span>
      </div>
    </Panel>
  );
}