import { useCallback, useEffect, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { Book, JournalTrade } from '../types';
import { formatFixed, formatInt, formatRatio } from '../lib/decimal';
import { formatDateTime } from '../lib/time';
import { EmptyState, ErrorState, LoadingState, Panel, SideTag, Tag, signedClassNumber } from '../components/primitives';
import { SETUP_META } from '../lib/theme';

type State = 'loading' | 'ready' | 'empty' | 'error';

/**
 * Journal — closed trades with realized PnL, R multiple, fees, funding and the
 * Reviewer's review note. R multiples read `n/a` when the backend has not computed one.
 */
export function JournalPage() {
  const [trades, setTrades] = useState<JournalTrade[]>([]);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);
  const [bookFilter, setBookFilter] = useState<Book | 'ALL'>('ALL');
  const [setupFilter, setSetupFilter] = useState<string>('');
  const [selected, setSelected] = useState<JournalTrade | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setState('loading');
    try {
      const res = await api.journal(100, signal);
      setTrades(res.trades);
      setState(res.trades.length === 0 ? 'empty' : 'ready');
      setError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setError(errorMessage(e));
      setState('error');
    }
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    void load(ac.signal);
    return () => ac.abort();
  }, [load]);

  const rows = trades
    .filter((t) => bookFilter === 'ALL' || t.book === bookFilter)
    .filter((t) => (setupFilter === '' ? true : t.setup === setupFilter));

  const stats = rows.reduce(
    (acc, t) => {
      acc.wins += Number(t.realized_pnl) > 0 ? 1 : 0;
      acc.fees += Number(t.fees);
      acc.funding += Number(t.funding);
      acc.net += Number(t.realized_pnl);
      return acc;
    },
    { wins: 0, fees: 0, funding: 0, net: 0 },
  );

  return (
    <div className="h-full min-h-0 p-1 grid gap-1" style={{ gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 320px)' }}>
      <Panel
        title="Trade journal"
        subtitle={`${rows.length} closed trades${bookFilter === 'ALL' ? '' : ` · ${bookFilter}`}`}
        state={state}
        errorText={error ?? undefined}
        emptyText="No closed trades yet"
        onRetry={() => void load()}
        testId="panel-journal"
        bodyClassName="flex flex-col"
        aside={
          <span className="flex items-center gap-1">
            <select
              value={bookFilter}
              onChange={(e) => setBookFilter(e.target.value as Book | 'ALL')}
              aria-label="Filter by book"
              data-testid="journal-book-filter"
            >
              <option value="ALL">ALL books</option>
              <option value="PAPER">PAPER</option>
              <option value="LIVE">LIVE</option>
            </select>
            <select
              value={setupFilter}
              onChange={(e) => setSetupFilter(e.target.value)}
              aria-label="Filter by setup"
              data-testid="journal-setup-filter"
            >
              <option value="">all setups</option>
              {Object.keys(SETUP_META).map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </span>
        }
      >
        <div className="flex-1 min-h-0 overflow-auto panel-scroll">
          {state === 'loading' ? <LoadingState label="Loading journal" /> : null}
          {state === 'error' ? <ErrorState label={error ?? 'Failed to load journal'} onRetry={() => void load()} /> : null}
          {state === 'empty' ? <EmptyState label="No closed trades yet" /> : null}
          {state !== 'loading' && rows.length === 0 && trades.length > 0 ? (
            <EmptyState label="No trades match the filters" />
          ) : null}
          {rows.length > 0 ? (
            <table className="dtable" data-testid="journal-table">
              <thead>
                <tr>
                  <th>closed</th>
                  <th>book</th>
                  <th>symbol</th>
                  <th>setup</th>
                  <th>side</th>
                  <th className="text-right">qty</th>
                  <th className="text-right">entry</th>
                  <th className="text-right">exit</th>
                  <th className="text-right" title="Realised PnL after fees and funding">
                    realised
                  </th>
                  <th className="text-right" title="R multiple — n/a until computed or sample < 30">
                    r
                  </th>
                  <th className="text-right">fees</th>
                  <th className="text-right">funding</th>
                  <th>exit reason</th>
                  <th>review note</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((t) => (
                  <tr
                    key={`${t.book}-${t.id}`}
                    onClick={() => setSelected(t)}
                    className={selected && selected.id === t.id && selected.book === t.book ? 'row-selected' : undefined}
                    data-testid={`journal-row-${t.id}`}
                  >
                    <td className="num text-[11px] text-ink2">{formatDateTime(t.closed_at)}</td>
                    <td>
                      <Tag kind={t.book === 'LIVE' ? 'live' : 'paper'}>{t.book}</Tag>
                    </td>
                    <td className="text-ink">{t.symbol}</td>
                    <td>
                      <Tag kind={t.setup === 'AGENT' ? 'warn' : 'neutral'} title={SETUP_META[t.setup]?.name ?? ''}>
                        {t.setup}
                      </Tag>
                    </td>
                    <td>
                      <SideTag side={t.side} />
                    </td>
                    <td className="text-right num text-[11px]">{formatFixed(t.qty, { dp: 4 })}</td>
                    <td className="text-right num text-[11px]">{formatFixed(t.entry_price, { dp: 2 })}</td>
                    <td className="text-right num text-[11px]">{formatFixed(t.exit_price, { dp: 2 })}</td>
                    <td className="text-right">
                      <span className={`num text-[11px] ${signedClassNumber(Number(t.realized_pnl))}`}>
                        {formatFixed(t.realized_pnl, { dp: 2, signed: true })}
                      </span>
                    </td>
                    <td className="text-right">
                      <span className={`num text-[11px] ${signedClassNumber(t.r_multiple)}`} data-testid={`journal-r-${t.id}`}>
                        {t.r_multiple === null ? 'n/a' : `${formatRatio(t.r_multiple, 2)}R`}
                      </span>
                    </td>
                    <td className="text-right num text-[11px] text-ink2">{formatFixed(t.fees, { dp: 4 })}</td>
                    <td className="text-right num text-[11px] text-ink2">{formatFixed(t.funding, { dp: 4 })}</td>
                    <td className="text-ink2">{t.close_reason ?? '—'}</td>
                    <td className="text-ink2" style={{ whiteSpace: 'normal', maxWidth: 280 }} title={t.review_note ?? ''}>
                      {t.review_note ? (
                        t.review_note
                      ) : (
                        <span className="label-b text-ink3">not reviewed</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
        </div>

        <div className="border-t border-line px-2 py-1 grid grid-cols-4 gap-x-3 shrink-0" data-testid="journal-totals">
          <span className="flex items-baseline justify-between gap-2">
            <span className="label">trades</span>
            <span className="num text-[11px]">{formatInt(rows.length)}</span>
          </span>
          <span className="flex items-baseline justify-between gap-2">
            <span className="label">wins</span>
            <span className="num text-[11px]">{formatInt(stats.wins)}</span>
          </span>
          <span className="flex items-baseline justify-between gap-2">
            <span className="label">net</span>
            <span className={`num text-[11px] ${signedClassNumber(stats.net)}`}>{formatFixed(String(stats.net), { dp: 2, signed: true })}</span>
          </span>
          <span className="flex items-baseline justify-between gap-2">
            <span className="label">fees+funding</span>
            <span className="num text-[11px] text-ink2">{formatFixed(String(stats.fees + stats.funding), { dp: 4 })}</span>
          </span>
        </div>
      </Panel>

      {/* Detail / selected trade */}
      <Panel title="Trade detail" state={selected ? 'ready' : 'empty'} emptyText="Select a closed trade" testId="panel-journal-detail">
        {selected ? (
          <div className="p-2 flex flex-col gap-1 overflow-y-auto panel-scroll h-full">
            <Row k="book" v={selected.book} />
            <Row k="symbol" v={selected.symbol} />
            <Row k="setup" v={`${selected.setup} — ${SETUP_META[selected.setup]?.name ?? ''}`} />
            <Row k="side" v={selected.side} />
            <Row k="qty" v={formatFixed(selected.qty, { dp: 6 })} />
            <Row k="entry" v={formatFixed(selected.entry_price, { dp: 2 })} />
            <Row k="exit" v={formatFixed(selected.exit_price, { dp: 2 })} />
            <Row k="realised" v={formatFixed(selected.realized_pnl, { dp: 4, signed: true })} />
            <Row k="r multiple" v={selected.r_multiple === null ? 'n/a' : `${formatRatio(selected.r_multiple, 2)}R`} />
            <Row k="fees" v={formatFixed(selected.fees, { dp: 6 })} />
            <Row k="funding" v={formatFixed(selected.funding, { dp: 6 })} />
            <Row k="opened" v={formatDateTime(selected.opened_at)} />
            <Row k="closed" v={formatDateTime(selected.closed_at)} />
            <Row k="exit reason" v={selected.close_reason ?? '—'} />
            <Row k="plan" v={selected.plan_id ?? 'no plan'} />
            <Row k="regime" v={selected.regime ?? 'n/a'} />
            <Row k="MAE" v={selected.mae_pct === null || selected.mae_pct === undefined ? 'n/a' : `${formatRatio(selected.mae_pct, 2)}%`} />
            <Row k="MFE" v={selected.mfe_pct === null || selected.mfe_pct === undefined ? 'n/a' : `${formatRatio(selected.mfe_pct, 2)}%`} />
            <div className="mt-1">
              <span className="label">review note</span>
              <p className="m-0 mt-0.5 text-[11px] text-ink2" style={{ whiteSpace: 'pre-wrap' }}>
                {selected.review_note ?? 'The Reviewer has not filed an observation for this trade.'}
              </p>
            </div>
          </div>
        ) : (
          <EmptyState label="Select a closed trade" />
        )}
      </Panel>
    </div>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2 border-b border-line pb-0.5">
      <span className="label shrink-0">{k}</span>
      <span className="num text-[11px] truncate text-right" title={v}>
        {v}
      </span>
    </div>
  );
}