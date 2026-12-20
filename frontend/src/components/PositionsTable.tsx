import type { Book, FillRow, PositionRow, PositionsResponse } from '../types';
import { formatFixed, formatMoney, formatPct, formatPrice, formatQty } from '../lib/decimal';
import { formatClock } from '../lib/time';
import { Bar, BookTag, EmptyState, Panel, SideTag, Tag, signedClassNumber } from './primitives';

export interface PositionsTableProps {
  data: PositionsResponse | null;
  fills: FillRow[];
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  activeBook: Book;
  /** Show both books when the user asks for ALL. */
  bookFilter: Book | 'ALL';
  onBookFilterChange: (book: Book | 'ALL') => void;
  selectedPositionId: number | null;
  onSelectPosition: (position: PositionRow) => void;
}

/**
 * Panel 7 — positions table: unrealized PnL, return, inline exposure bar,
 * plus a recent-fills strip and the totals row (unrealized, realized today, margin used).
 *
 * Contract §10: realized and unrealized PnL are always shown apart, and every money
 * figure carries a `book` tag; PAPER and LIVE are never summed.
 */
export function PositionsTable({
  data,
  fills,
  state,
  errorText,
  onRetry,
  stale,
  activeBook,
  bookFilter,
  onBookFilterChange,
  selectedPositionId,
  onSelectPosition,
}: PositionsTableProps) {
  const positions = data?.positions.filter((p) => bookFilter === 'ALL' || p.book === bookFilter) ?? [];
  const totals = data?.totals ?? null;
  const recentFills = fills.slice(0, 8);

  const renderRow = (p: PositionRow) => {
    const selected = selectedPositionId === p.id;
    return (
      <tr
        key={`${p.book}-${p.id}`}
        className={selected ? 'row-selected' : undefined}
        data-testid={`position-row-${p.id}`}
        onClick={() => onSelectPosition(p)}
        title={`${p.symbol} ${p.side} ${p.qty} @ ${formatPrice(p.entry_price)} · mark ${formatPrice(p.mark_price)} · stop ${
          p.stop_price ? formatPrice(p.stop_price) : 'none'
        } · loss at stop ${formatFixed(p.loss_at_stop, { dp: 2 })} · liq ${
          p.liquidation_price ? formatPrice(p.liquidation_price) : 'n/a'
        } · leverage ${p.leverage}x · margin ${formatFixed(p.isolated_margin, { dp: 2 })}`}
      >
        <td>
          <span className="flex items-center gap-0.5">
            <BookTag book={p.book} />
            {p.is_foreign ? (
              <Tag kind="warn" title="Foreign manual position — displayed and counted, never touched">
                FRN
              </Tag>
            ) : null}
          </span>
        </td>
        <td className="text-ink" title={p.plan_id ?? 'no plan'}>
          {p.symbol}
        </td>
        <td>
          <SideTag side={p.side} />
        </td>
        <td className="text-right num text-[11px]">{formatQty(p.qty, 3)}</td>
        <td className="text-right num text-[11px]">{formatPrice(p.entry_price)}</td>
        <td className="text-right num text-[11px] text-ink2">{formatPrice(p.mark_price)}</td>
        <td className="text-right">
          <span className={`num text-[11px] ${signedClassNumber(Number(p.unrealized_pnl))}`} data-testid={`position-upnl-${p.id}`}>
            {formatFixed(p.unrealized_pnl, { dp: 2, signed: true })}
          </span>
        </td>
        <td className="text-right">
          <span className={`num text-[11px] ${signedClassNumber(p.return_pct)}`}>{formatPct(p.return_pct, 2)}</span>
        </td>
        <td style={{ width: 42 }}>
          <Bar
            ratio={p.exposure_pct / 100}
            color={p.side === 'LONG' ? 'var(--nd-long)' : 'var(--nd-short)'}
            height={5}
            title={`exposure ${formatFixed(String(p.exposure_pct), { dp: 1 })}% of book equity`}
          />
        </td>
        <td className="text-right">
          {p.protection_state === 'PROTECTED' ? (
            <Tag kind="long" title="stop is live on the exchange">
              OK
            </Tag>
          ) : p.protection_state === 'PROTECTION_PENDING' ? (
            <Tag kind="warn">PEND</Tag>
          ) : p.protection_state === 'EXITING' ? (
            <Tag kind="warn">EXIT</Tag>
          ) : (
            <Tag kind="short" title="no live stop — kill switch and position manager govern">
              UNPROT
            </Tag>
          )}
        </td>
      </tr>
    );
  };

  return (
    <Panel
      title="Positions"
      subtitle={totals ? `${positions.length} open · ${activeBook}` : undefined}
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No open positions"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-positions"
      testId="panel-positions"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1" role="group" aria-label="Book filter">
          {(['ALL', 'PAPER', 'LIVE'] as const).map((b) => (
            <button
              key={b}
              type="button"
              className={`btn px-1 py-0 ${bookFilter === b ? 'btn-ok' : ''}`}
              aria-pressed={bookFilter === b}
              onClick={() => onBookFilterChange(b)}
              data-testid={`positions-filter-${b}`}
            >
              {b}
            </button>
          ))}
        </span>
      }
    >
      <div className="flex-1 min-h-0 overflow-y-auto panel-scroll">
        <table className="dtable">
          <thead>
            <tr>
              <th>book</th>
              <th>symbol</th>
              <th>side</th>
              <th className="text-right">qty</th>
              <th className="text-right">entry</th>
              <th className="text-right">mark</th>
              <th className="text-right" title="Unrealized PnL — never mixed with realized">
                u-pnl
              </th>
              <th className="text-right">ret</th>
              <th title="Exposure as a share of book equity">exp</th>
              <th title="Protection state: PROTECTED / PROTECTION_PENDING / EXITING / UNPROTECTED">prot</th>
            </tr>
          </thead>
          <tbody>{positions.map(renderRow)}</tbody>
        </table>
        {positions.length === 0 ? <EmptyState label="No open positions" /> : null}
      </div>

      {/* Recent fills strip: the last 8 fills, side-coloured. */}
      <div className="border-t border-line shrink-0" data-testid="recent-fills">
        <div className="flex items-center justify-between px-2 py-0.5">
          <span className="label">recent fills</span>
          <span className="label-b">{fills.length} total</span>
        </div>
        <div className="px-2 pb-1 flex items-center gap-2 overflow-x-auto min-w-0" style={{ minHeight: 20 }}>
          {recentFills.length === 0 ? (
            <span className="label-b text-ink3">no fills</span>
          ) : (
            recentFills.map((f) => (
              <span
                key={f.id}
                className="flex items-center gap-1 shrink-0"
                title={`${f.book} ${f.role} ${f.side} ${f.qty} @ ${f.price} · fee ${f.fee} · realized ${f.realized_pnl}${f.sensitivity ? ` · ${f.sensitivity}` : ''}`}
                data-testid="fill-chip"
              >
                <span className="label-b text-ink3">{formatClock(f.ts)}</span>
                <span className="num text-[10.5px]">{f.symbol}</span>
                <span
                  className="num text-[10.5px]"
                  style={{ color: f.side === 'BUY' ? 'var(--nd-long)' : 'var(--nd-short)' }}
                >
                  {f.side === 'BUY' ? 'B' : 'S'}
                </span>
                <span className="num text-[10.5px]">{formatQty(f.qty, 3)}</span>
                <span className="num text-[10.5px]">{formatPrice(f.price)}</span>
                <span
                  className={`num text-[10.5px] ${signedClassNumber(Number(f.realized_pnl))}`}
                  title="realized PnL on this fill"
                >
                  {formatFixed(f.realized_pnl, { dp: 2, signed: true })}
                </span>
                <span className="label-b text-ink3" title={f.is_maker ? 'maker' : 'taker'}>
                  {f.is_maker ? 'M' : 'T'}
                </span>
                <span className="text-ink3" aria-hidden="true">
                  ·
                </span>
              </span>
            ))
          )}
        </div>
      </div>

      {/* Totals: unrealized, realized today and margin used, each kept apart. */}
      <div className="border-t border-line px-2 py-1 shrink-0 grid grid-cols-2 gap-x-3 gap-y-0.5" data-testid="positions-totals">
        <span className="flex items-baseline justify-between gap-2">
          <span className="label">unrealized</span>
          <span className={`num text-[11px] ${signedClassNumber(totals ? Number(totals.unrealized) : null)}`}>
            {totals ? formatMoney(totals.unrealized) : 'n/a'}
          </span>
        </span>
        <span className="flex items-baseline justify-between gap-2">
          <span className="label">realized today</span>
          <span className={`num text-[11px] ${signedClassNumber(totals ? Number(totals.realized_today) : null)}`}>
            {totals ? formatMoney(totals.realized_today) : 'n/a'}
          </span>
        </span>
        <span className="flex items-baseline justify-between gap-2">
          <span className="label">margin used</span>
          <span className="num text-[11px]">{totals ? formatMoney(totals.margin_used) : 'n/a'}</span>
        </span>
        <span className="flex items-baseline justify-between gap-2">
          <span className="label">loss @stop</span>
          <span className={`num text-[11px] ${signedClassNumber(totals ? Number(totals.loss_at_stop) : null)}`}>
            {totals ? formatMoney(totals.loss_at_stop) : 'n/a'}
          </span>
        </span>
        <span className="flex items-baseline justify-between gap-2 col-span-2">
          <span className="label">exposure</span>
          <span className="flex items-center gap-2 flex-1 justify-end">
            <span style={{ width: 90 }}>
              <Bar
                ratio={(totals?.exposure_pct ?? 0) / 100}
                color="var(--nd-accent)"
                height={5}
                title={`gross exposure ${formatFixed(String(totals?.exposure_pct ?? 0), { dp: 1 })}% of equity`}
              />
            </span>
            <span className="num text-[11px]">{totals ? formatPct(totals.exposure_pct, 1, false) : 'n/a'}</span>
          </span>
        </span>
      </div>
    </Panel>
  );
}