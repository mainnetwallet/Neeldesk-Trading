import type { DataQuality, TapePrint } from '../types';
import { formatPrice, formatQty } from '../lib/decimal';
import { formatClock, formatAge, qualityAge } from '../lib/time';
import { Panel } from './primitives';

export interface TradeTapeProps {
  prints: TapePrint[];
  quality: DataQuality | null;
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  symbol: string;
}

/**
 * Panel 4 — trade tape: live prints, side-coloured, maker/taker flagged.
 * The newest print is at the top; rows never reorder after render (append-only key by ts+price).
 */
export function TradeTape({
  prints,
  quality,
  state,
  errorText,
  onRetry,
  stale,
  symbol,
}: TradeTapeProps) {
  const now = Date.now();
  const buys = prints.filter((p) => p.side === 'BUY').length;
  const buyRatio = prints.length ? buys / prints.length : 0.5;

  return (
    <Panel
      title="Tape"
      subtitle={symbol}
      quality={quality}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No prints yet"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-tape"
      testId="panel-tape"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1.5">
          <span className="label-b" title={`${buys} buys of ${prints.length} prints`}>
            Δ {prints.length ? `${(buyRatio * 100).toFixed(0)}% buy` : 'n/a'}
          </span>
          <span className="label-b" title="Last print age">
            {quality ? formatAge(qualityAge(quality, now)) : 'n/a'}
          </span>
        </span>
      }
    >
      <div className="flex items-center justify-between px-2 py-0.5 border-b border-line shrink-0">
        <span className="label">time</span>
        <span className="label flex-1 text-right">price</span>
        <span className="label flex-1 text-right">size</span>
        <span className="label w-[34px] text-right">kind</span>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto panel-scroll" data-testid="tape-rows">
        {prints.map((print, i) => (
          <div
            key={`${print.ts}-${print.price}-${i}`}
            className="flex items-center justify-between px-2 hover:bg-[var(--nd-hover)]"
            style={{ height: 15 }}
            data-testid="tape-row"
            data-side={print.side}
          >
            <span className="label-b w-[58px]">{formatClock(print.ts)}</span>
            <span
              className="num text-[11px] flex-1 text-right"
              style={{ color: print.side === 'BUY' ? 'var(--nd-long)' : 'var(--nd-short)' }}
            >
              {formatPrice(print.price)}
            </span>
            <span className="num text-[11px] flex-1 text-right">{formatQty(print.qty, 4)}</span>
            <span className="label-b w-[34px] text-right" title={print.is_maker ? 'maker' : 'taker'}>
              {print.is_maker ? 'M' : 'T'}
            </span>
          </div>
        ))}
      </div>
    </Panel>
  );
}