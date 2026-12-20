import type { DataQuality, StripItem } from '../types';
import { formatFixed, formatMoney, formatPct, formatPrice } from '../lib/decimal';
import { formatAge, qualityAge } from '../lib/time';
import { Panel, signedClassNumber } from './primitives';

export interface PriceStripProps {
  items: StripItem[];
  quality: DataQuality | null;
  asOf: string | null;
  /** Panel-level state, owned by the page. */
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  onSelectSymbol: (symbol: string) => void;
  selectedSymbol: string;
}

/**
 * Panel 1 — top price strip.
 * One row per watched symbol: last, 24h %, funding, spread, staleness dot.
 */
export function PriceStrip({
  items,
  quality,
  asOf,
  state,
  errorText,
  onRetry,
  stale,
  onSelectSymbol,
  selectedSymbol,
}: PriceStripProps) {
  const now = Date.now();
  return (
    <Panel
      title="Market strip"
      subtitle={asOf ? `as of ${formatAge(qualityAge(quality, now))} ago` : undefined}
      quality={quality}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No watched symbols configured"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-strip"
      testId="panel-strip"
      bodyClassName="px-1 py-0.5"
    >
      {/* The strip is a horizontally scrollable rail on desktop but must never widen the
          mobile page: `overflow-x-auto` + `min-w-0` keeps the overflow inside the panel. */}
      <div
        className="flex gap-1 min-w-0 h-full items-stretch overflow-x-auto max-[480px]:overflow-x-auto"
        role="list"
        aria-label="Watched symbols"
      >
        {items.map((item) => {
          const age = qualityAge(item.quality, now);
          const itemStale = item.quality.stale || (Number.isFinite(age) && age > 15);
          const selected = item.symbol === selectedSymbol;
          return (
            <button
              key={item.symbol}
              type="button"
              role="listitem"
              onClick={() => onSelectSymbol(item.symbol)}
              className={`flex flex-col justify-center gap-0 px-2 py-1 min-w-[124px] text-left border ${
                selected ? 'border-accent bg-[var(--nd-selected)]' : 'border-line bg-panel hover:bg-[var(--nd-hover)]'
              } ${itemStale ? 'panel-stale' : ''}`}
              aria-pressed={selected}
              aria-label={`${item.symbol} last ${item.last}, 24 hour change ${item.change_pct_24h} percent`}
              data-testid={`strip-${item.symbol}`}
            >
              <span className="flex items-center gap-1.5">
                <span
                  aria-hidden="true"
                  style={{
                    width: 5,
                    height: 5,
                    borderRadius: 1,
                    flex: '0 0 auto',
                    background: itemStale ? 'var(--nd-warning)' : 'var(--nd-long)',
                  }}
                  title={itemStale ? `stale ${formatAge(age)}` : 'fresh'}
                />
                <span className="label-b text-ink">{item.symbol}</span>
                <span className={`num text-[10.5px] ml-auto ${signedClassNumber(item.change_pct_24h)}`}>
                  {formatPct(item.change_pct_24h, 2)}
                </span>
              </span>
              <span className="num text-[13px] leading-tight text-ink" data-testid={`strip-${item.symbol}-last`}>
                {formatPrice(item.last)}
              </span>
              <span className="flex items-center gap-2 leading-none">
                <span className="label-b" title="Funding rate">
                  f {formatFixed(item.funding_rate, { dp: 4 })}
                </span>
                <span className="label-b" title="Spread in basis points">
                  s {formatFixed(String(item.spread_bps), { dp: 1 })}
                </span>
                <span className="label-b ml-auto" title="24h quote volume">
                  {formatMoney(item.quote_volume_24h, { dp: 0 })}
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </Panel>
  );
}