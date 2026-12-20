import { useCallback, useEffect, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { Regime, ScannerItem, ScannerResponse } from '../types';
import { formatFixed, formatInt, formatMoney, formatPct, formatPrice } from '../lib/decimal';
import { EmptyState, ErrorState, LoadingState, Panel, Tag } from '../components/primitives';
import { REGIME_LABEL, SETUP_META } from '../lib/theme';

type State = 'loading' | 'ready' | 'empty' | 'error';
type SortKey = 'rank' | 'quote_volume_24h' | 'spread_bps' | 'atr_pct_14' | 'listing_days';

const REGIME_KIND: Record<Regime, 'long' | 'short' | 'warn' | 'neutral'> = {
  TREND_UP: 'long',
  TREND_DOWN: 'short',
  RANGE: 'neutral',
  SQUEEZE: 'warn',
  SHOCK: 'warn',
};

/**
 * Scanner — the ranked universe table.
 * Every column shown is a contract field from `GET /api/scanner`; the notes column is
 * rendered verbatim and never paraphrased.
 */
export function ScannerPage() {
  const [data, setData] = useState<ScannerResponse | null>(null);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);
  const [sort, setSort] = useState<{ key: SortKey; dir: 'asc' | 'desc' }>({ key: 'rank', dir: 'asc' });
  const [regimeFilter, setRegimeFilter] = useState<Regime | 'ALL'>('ALL');
  const [minVolume, setMinVolume] = useState('');
  const [query, setQuery] = useState('');

  const load = useCallback(async (signal?: AbortSignal) => {
    setState('loading');
    try {
      const res = await api.scanner(signal);
      setData(res);
      setState(res.items.length === 0 ? 'empty' : 'ready');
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

  const items = (data?.items ?? [])
    .filter((i) => regimeFilter === 'ALL' || i.regime === regimeFilter)
    .filter((i) => (minVolume === '' ? true : Number(i.quote_volume_24h) >= Number(minVolume)))
    .filter((i) => (query === '' ? true : i.symbol.toLowerCase().includes(query.toLowerCase())))
    .sort((a, b) => {
      const dir = sort.dir === 'asc' ? 1 : -1;
      if (sort.key === 'rank') return (a.rank - b.rank) * dir;
      if (sort.key === 'spread_bps') return (a.spread_bps - b.spread_bps) * dir;
      if (sort.key === 'atr_pct_14') return (a.atr_pct_14 - b.atr_pct_14) * dir;
      if (sort.key === 'listing_days') return (a.listing_days - b.listing_days) * dir;
      return (Number(a.quote_volume_24h) - Number(b.quote_volume_24h)) * dir;
    });

  const sortButton = (key: SortKey, label: string) => (
    <button
      type="button"
      className="bg-transparent border-0 p-0 cursor-pointer label"
      onClick={() => setSort((s) => ({ key, dir: s.key === key && s.dir === 'asc' ? 'desc' : 'asc' }))}
      aria-label={`Sort by ${label}`}
      data-testid={`sort-${key}`}
    >
      {label}
      {sort.key === key ? (sort.dir === 'asc' ? ' ▲' : ' ▼') : ''}
    </button>
  );

  return (
    <div className="h-full min-h-0 flex flex-col p-1 gap-1">
      <Panel
        title="Scanner universe"
        subtitle={data ? `${data.universe_size} symbols scanned · as of ${data.as_of}` : undefined}
        state={state}
        errorText={error ?? undefined}
        emptyText="No symbols passed the universe filters"
        onRetry={() => void load()}
        testId="panel-scanner"
        bodyClassName="flex flex-col"
        aside={
          <span className="label-b" title="Universe filters: quote volume, spread, listing age">
            filters: volume / spread / listing age
          </span>
        }
      >
        <div className="flex items-center gap-2 px-2 py-1 border-b border-line shrink-0 flex-wrap">
          <label className="flex items-center gap-1">
            <span className="label">regime</span>
            <select
              value={regimeFilter}
              onChange={(e) => setRegimeFilter(e.target.value as Regime | 'ALL')}
              data-testid="scanner-regime"
            >
              <option value="ALL">ALL</option>
              {Object.keys(REGIME_LABEL).map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-1">
            <span className="label">min 24h quote vol</span>
            <input
              value={minVolume}
              onChange={(e) => setMinVolume(e.target.value.replace(/[^0-9.]/g, ''))}
              placeholder="0"
              style={{ width: 96 }}
              data-testid="scanner-min-volume"
            />
          </label>
          <label className="flex items-center gap-1">
            <span className="label">symbol</span>
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="BTC"
              style={{ width: 96 }}
              data-testid="scanner-symbol"
            />
          </label>
          <span className="label-b ml-auto" data-testid="scanner-count">
            {items.length} rows
          </span>
        </div>

        <div className="flex-1 min-h-0 overflow-auto panel-scroll">
          {state === 'loading' ? <LoadingState label="Loading scanner" /> : null}
          {state === 'error' ? <ErrorState label={error ?? 'Failed to load scanner'} onRetry={() => void load()} /> : null}
          {state === 'ready' || state === 'empty' ? (
            items.length === 0 ? (
              <EmptyState label="No symbols match the filters" />
            ) : (
              <table className="dtable" data-testid="scanner-table">
                <thead>
                  <tr>
                    <th>{sortButton('rank', 'rank')}</th>
                    <th>symbol</th>
                    <th className="text-right">{sortButton('quote_volume_24h', '24h quote vol')}</th>
                    <th className="text-right">{sortButton('spread_bps', 'spread bps')}</th>
                    <th className="text-right">{sortButton('listing_days', 'listing days')}</th>
                    <th>regime</th>
                    <th className="text-right">{sortButton('atr_pct_14', 'atr% 14')}</th>
                    <th>signals today</th>
                    <th className="text-right" title="Minimum order notional at the current reference price">
                      min notional
                    </th>
                    <th className="text-right" title="Margin required at 1x leverage">
                      min margin 1x
                    </th>
                    <th className="text-right">last</th>
                    <th>notes</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((item: ScannerItem) => (
                    <tr key={item.symbol} data-testid={`scanner-row-${item.symbol}`}>
                      <td className="num text-[11px]">{item.rank}</td>
                      <td className="text-ink">{item.symbol}</td>
                      <td className="text-right num text-[11px]">{formatMoney(item.quote_volume_24h, { dp: 0 })}</td>
                      <td className="text-right num text-[11px]">{formatFixed(String(item.spread_bps), { dp: 2 })}</td>
                      <td className="text-right num text-[11px]">{formatInt(item.listing_days)}</td>
                      <td>
                        <Tag kind={REGIME_KIND[item.regime]} title={REGIME_LABEL[item.regime] ?? item.regime}>
                          {item.regime}
                        </Tag>
                      </td>
                      <td className="text-right num text-[11px]">{formatPct(item.atr_pct_14, 2, false)}</td>
                      <td>
                        {item.signals_today.length === 0 ? (
                          <span className="label-b text-ink3">none</span>
                        ) : (
                          <span className="flex items-center gap-1">
                            {item.signals_today.map((s) => (
                              <Tag key={s} kind={s === 'AGENT' ? 'warn' : 'neutral'} title={SETUP_META[s]?.name ?? s}>
                                {s}
                              </Tag>
                            ))}
                          </span>
                        )}
                      </td>
                      <td className="text-right num text-[11px]">{formatMoney(item.min_order_notional)}</td>
                      <td className="text-right num text-[11px]">{formatMoney(item.min_margin_at_1x)}</td>
                      <td className="text-right num text-[11px]">{formatPrice(item.last)}</td>
                      <td className="text-ink2" style={{ whiteSpace: 'normal', maxWidth: 240 }} title={item.notes}>
                        {item.notes || <span className="text-ink3">—</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )
          ) : null}
        </div>
      </Panel>
    </div>
  );
}