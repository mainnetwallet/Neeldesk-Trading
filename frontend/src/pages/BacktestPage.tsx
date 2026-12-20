import { useCallback, useEffect, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { BacktestRun, BacktestRunRequest, BacktestWindow, SetupId } from '../types';
import { formatDate, formatDateTime } from '../lib/time';
import { formatFixed, formatInt, formatRatio } from '../lib/decimal';
import { EmptyState, ErrorState, LoadingState, Panel, Tag } from '../components/primitives';
import { SETUP_ORDER } from '../lib/theme';

type State = 'loading' | 'ready' | 'empty' | 'error';

const WINDOW_KIND: Record<string, 'long' | 'warn' | 'neutral'> = {
  TRAIN: 'neutral',
  VALIDATION: 'warn',
  TEST: 'long',
};

/**
 * Backtest — form, run list and results with windows, bootstrap CIs, the
 * PROXY_SLIPPAGE label, the parameter-sets-tried/overfitting note and the
 * survivorship note.
 */
export function BacktestPage() {
  const [runs, setRuns] = useState<BacktestRun[]>([]);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [selected, setSelected] = useState<BacktestRun | null>(null);
  const [submitBusy, setSubmitBusy] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitNotice, setSubmitNotice] = useState<string | null>(null);

  const [form, setForm] = useState<BacktestRunRequest>({
    setups: ['S0', 'S1'],
    symbols: ['BTCUSDT'],
    start_date: '2024-01-01',
    end_date: '2025-01-01',
    train_days: 180,
    validation_days: 60,
    test_days: 60,
    step_days: 60,
    slippage_model: 'PROXY_SLIPPAGE',
    risk_pct: 0.5,
    balance: '10000',
  });
  const [symbolText, setSymbolText] = useState('BTCUSDT');

  const loadRuns = useCallback(async (signal?: AbortSignal) => {
    setState('loading');
    try {
      const res = await api.backtestRuns(signal);
      setRuns(res.runs);
      setState(res.runs.length === 0 ? 'empty' : 'ready');
      setError(null);
      if (res.runs.length > 0 && !selectedId) setSelectedId(res.runs[0].run_id);
    } catch (e) {
      if (signal?.aborted) return;
      setError(errorMessage(e));
      setState('error');
    }
  }, [selectedId]);

  useEffect(() => {
    const ac = new AbortController();
    void loadRuns(ac.signal);
    return () => ac.abort();
  }, [loadRuns]);

  useEffect(() => {
    if (!selectedId) {
      setSelected(null);
      return;
    }
    const ac = new AbortController();
    void (async () => {
      try {
        setSelected(await api.backtestRun(selectedId, ac.signal));
      } catch (e) {
        if (!ac.signal.aborted) setSubmitError(errorMessage(e));
      }
    })();
    return () => ac.abort();
  }, [selectedId]);

  const toggleSetup = (s: SetupId) =>
    setForm((f) => ({
      ...f,
      setups: f.setups.includes(s) ? f.setups.filter((x) => x !== s) : [...f.setups, s],
    }));

  const onSubmit = async () => {
    setSubmitBusy(true);
    setSubmitError(null);
    setSubmitNotice(null);
    try {
      const payload: BacktestRunRequest = {
        ...form,
        symbols: symbolText
          .split(',')
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean),
      };
      const res = await api.runBacktest(payload);
      setSubmitNotice(`Run ${res.run_id} queued (status ${res.status}).`);
      await loadRuns();
    } catch (e) {
      setSubmitError(errorMessage(e));
    } finally {
      setSubmitBusy(false);
    }
  };

  return (
    <div className="h-full min-h-0 p-1 grid gap-1 overflow-hidden" style={{ gridTemplateColumns: 'minmax(0, 340px) minmax(0, 1fr)' }}>
      {/* Form + run list */}
      <div className="flex flex-col gap-1 min-h-0">
        <Panel title="New backtest" state="ready" testId="panel-backtest-form" bodyClassName="p-2 overflow-y-auto panel-scroll">
          <div className="flex flex-col gap-2">
            <fieldset className="border border-line p-1.5 m-0">
              <legend className="label px-1">setups</legend>
              <div className="flex flex-wrap gap-1">
                {SETUP_ORDER.map((s) => (
                  <label key={s} className="flex items-center gap-1 text-[11px]">
                    <input
                      type="checkbox"
                      checked={form.setups.includes(s)}
                      onChange={() => toggleSetup(s)}
                      data-testid={`bt-setup-${s}`}
                      style={{ width: 12, height: 12 }}
                    />
                    <span className="num">{s}</span>
                  </label>
                ))}
              </div>
            </fieldset>

            <label className="flex flex-col gap-0.5">
              <span className="label">symbols (comma separated)</span>
              <input
                value={symbolText}
                onChange={(e) => setSymbolText(e.target.value)}
                placeholder="BTCUSDT, ETHUSDT"
                data-testid="bt-symbols"
              />
            </label>

            <div className="grid grid-cols-2 gap-2">
              <NumField label="start date" type="date" value={form.start_date} onChange={(v) => setForm((f) => ({ ...f, start_date: v }))} testId="bt-start" />
              <NumField label="end date" type="date" value={form.end_date} onChange={(v) => setForm((f) => ({ ...f, end_date: v }))} testId="bt-end" />
              <NumField label="train days" value={String(form.train_days)} onChange={(v) => setForm((f) => ({ ...f, train_days: Number(v) || 0 }))} testId="bt-train" />
              <NumField label="validation days" value={String(form.validation_days)} onChange={(v) => setForm((f) => ({ ...f, validation_days: Number(v) || 0 }))} testId="bt-validation" />
              <NumField label="test days" value={String(form.test_days)} onChange={(v) => setForm((f) => ({ ...f, test_days: Number(v) || 0 }))} testId="bt-test" />
              <NumField label="step days" value={String(form.step_days)} onChange={(v) => setForm((f) => ({ ...f, step_days: Number(v) || 0 }))} testId="bt-step" />
              <NumField label="risk % per trade" value={String(form.risk_pct)} onChange={(v) => setForm((f) => ({ ...f, risk_pct: Number(v) || 0 }))} testId="bt-risk" />
              <NumField label="balance" value={form.balance} onChange={(v) => setForm((f) => ({ ...f, balance: v }))} testId="bt-balance" />
            </div>

            <label className="flex flex-col gap-0.5">
              <span className="label">slippage model</span>
              <select
                value={form.slippage_model}
                onChange={(e) => setForm((f) => ({ ...f, slippage_model: e.target.value }))}
                data-testid="bt-slippage"
              >
                <option value="PROXY_SLIPPAGE">PROXY_SLIPPAGE</option>
                <option value="L2">L2 (order-book walk)</option>
              </select>
            </label>

            <p className="m-0 text-[10.5px]" style={{ color: 'var(--nd-warning)' }}>
              PROXY_SLIPPAGE is a proxy, not measured book-walk slippage: results from it are optimistic for size
              that would consume more than the visible top of book.
            </p>

            <button
              type="button"
              className="btn btn-ok self-start"
              onClick={() => void onSubmit()}
              disabled={submitBusy || form.setups.length === 0}
              data-testid="bt-submit"
            >
              {submitBusy ? 'Submitting…' : 'Run walk-forward backtest'}
            </button>
            {form.setups.length === 0 ? (
              <span className="label-b" style={{ color: 'var(--nd-warning)' }}>
                select at least one setup
              </span>
            ) : null}
            {submitNotice ? (
              <p className="m-0 text-[11px]" style={{ color: 'var(--nd-long)' }} role="status" data-testid="bt-notice">
                {submitNotice}
              </p>
            ) : null}
            {submitError ? (
              <p className="m-0 text-[11px]" style={{ color: 'var(--nd-short)' }} role="alert" data-testid="bt-error">
                {submitError}
              </p>
            ) : null}
          </div>
        </Panel>

        <Panel
          title="Runs"
          subtitle={`${runs.length} runs`}
          state={state}
          errorText={error ?? undefined}
          emptyText="No backtest runs yet"
          onRetry={() => void loadRuns()}
          testId="panel-backtest-runs"
          bodyClassName="overflow-y-auto panel-scroll"
        >
          {state === 'loading' ? <LoadingState label="Loading runs" /> : null}
          {state === 'error' ? <ErrorState label={error ?? 'Failed'} onRetry={() => void loadRuns()} /> : null}
          {runs.map((r) => (
            <button
              key={r.run_id}
              type="button"
              onClick={() => setSelectedId(r.run_id)}
              className={`w-full text-left px-2 py-1 border-b border-line bg-transparent ${
                r.run_id === selectedId ? 'row-selected' : 'hover:bg-[var(--nd-hover)]'
              }`}
              aria-pressed={r.run_id === selectedId}
              data-testid={`bt-run-${r.run_id}`}
            >
              <span className="flex items-center gap-1.5">
                <span className="num text-[11px] text-ink">{r.run_id}</span>
                <Tag
                  kind={r.status === 'COMPLETED' ? 'long' : r.status === 'FAILED' ? 'short' : 'warn'}
                >
                  {r.status}
                </Tag>
                <span className="label-b ml-auto" title="slippage model">
                  {r.slippage_model}
                </span>
              </span>
              <span className="label-b text-ink3">
                {r.setups.join(' ')} · {r.symbols.join(' ')} · {r.finished_at ? formatDateTime(r.finished_at) : 'running'}
              </span>
            </button>
          ))}
          {state === 'empty' ? <EmptyState label="No backtest runs yet" /> : null}
        </Panel>
      </div>

      {/* Results */}
      <Panel
        title="Results"
        subtitle={selected ? `${selected.run_id} · ${selected.status}` : undefined}
        state={selected ? 'ready' : 'empty'}
        emptyText="Select a run to see its windows and confidence intervals"
        testId="panel-backtest-results"
        bodyClassName="overflow-y-auto panel-scroll p-2"
        aside={
          selected ? (
            <span className="flex items-center gap-1.5">
              <Tag kind="warn" title="Slippage model used by this run">
                {selected.slippage_model}
              </Tag>
              {selected.error ? <Tag kind="short">ERROR</Tag> : null}
            </span>
          ) : null
        }
      >
        {!selected ? (
          <EmptyState label="Select a run to see its windows and confidence intervals" />
        ) : selected.error ? (
          <ErrorState label={selected.error} />
        ) : !selected.results ? (
          <div className="state-block" role="status">
            Run {selected.status.toLowerCase()} — results are not available yet.
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <section className="grid grid-cols-4 gap-2">
              <Fact k="started" v={selected.started_at ? formatDateTime(selected.started_at) : 'n/a'} />
              <Fact k="finished" v={selected.finished_at ? formatDateTime(selected.finished_at) : 'running'} />
              <Fact k="setups" v={selected.setups.join(', ')} />
              <Fact k="symbols" v={selected.symbols.join(', ')} />
            </section>

            <section>
              <h3 className="label m-0 mb-1">Walk-forward windows · bootstrap 95% CIs</h3>
              <table className="dtable" data-testid="bt-windows">
                <thead>
                  <tr>
                    <th>window</th>
                    <th>start</th>
                    <th>end</th>
                    <th className="text-right">trades</th>
                    <th className="text-right">net pnl</th>
                    <th className="text-right">expectancy</th>
                    <th className="text-right">max dd</th>
                    <th className="text-right" title="Bootstrap 95% confidence interval for expectancy in R">
                      expectancy ci95
                    </th>
                    <th className="text-right" title="Bootstrap 95% confidence interval for max drawdown %">
                      drawdown ci95
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {selected.results.windows.map((w: BacktestWindow) => (
                    <tr key={`${w.window}-${w.start}`} data-testid={`bt-window-${w.window}`}>
                      <td>
                        <Tag kind={WINDOW_KIND[w.window] ?? 'neutral'}>{w.window}</Tag>
                      </td>
                      <td className="num text-[11px]">{formatDate(w.start)}</td>
                      <td className="num text-[11px]">{formatDate(w.end)}</td>
                      <td className="text-right num text-[11px]">{formatInt(w.trades)}</td>
                      <td className="text-right num text-[11px]">{formatFixed(w.net_pnl, { dp: 2, signed: true })}</td>
                      <td className="text-right">
                        <span className="num text-[11px]" data-na={w.expectancy_r === null ? 'true' : 'false'}>
                          {w.expectancy_r === null ? 'n/a' : `${formatRatio(w.expectancy_r, 2)}R`}
                        </span>
                      </td>
                      <td className="text-right num text-[11px]">
                        {w.max_drawdown_pct === null ? 'n/a' : `${formatRatio(w.max_drawdown_pct, 2)}%`}
                      </td>
                      <td className="text-right num text-[11px] text-ink2">
                        [{formatRatio(w.bootstrap.expectancy_r_ci95[0], 2)}, {formatRatio(w.bootstrap.expectancy_r_ci95[1], 2)}]
                      </td>
                      <td className="text-right num text-[11px] text-ink2">
                        [{formatRatio(w.bootstrap.drawdown_ci95[0], 2)}, {formatRatio(w.bootstrap.drawdown_ci95[1], 2)}]
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>

            <section className="grid grid-cols-2 gap-2">
              <NoteCard
                title={`Overfitting · parameter sets tried: ${formatInt(selected.results.parameter_sets_tried)}`}
                body={selected.results.overfitting_note}
                testId="bt-overfitting"
                kind="warn"
              />
              <NoteCard title="Out-of-sample protocol" body={selected.results.oos_note} testId="bt-oos" kind="neutral" />
              <NoteCard
                title="Survivorship"
                body={selected.results.survivorship_note}
                testId="bt-survivorship"
                kind="neutral"
              />
              <NoteCard
                title={`Buy & hold · ${selected.results.buy_hold.symbol}`}
                body={`${formatRatio(selected.results.buy_hold.return_pct, 2)}%${
                  selected.results.buy_hold.vol_matched
                    ? ' (volatility matched)'
                    : ' — NOT volatility matched, so this is not a like-for-like comparison.'
                }`}
                testId="bt-buyhold"
                kind={selected.results.buy_hold.vol_matched ? 'neutral' : 'warn'}
              />
            </section>
          </div>
        )}
      </Panel>
    </div>
  );
}

function NumField({
  label,
  value,
  onChange,
  type = 'text',
  testId,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  type?: string;
  testId: string;
}) {
  return (
    <label className="flex flex-col gap-0.5">
      <span className="label">{label}</span>
      <input type={type} value={value} onChange={(e) => onChange(e.target.value)} data-testid={testId} />
    </label>
  );
}

function Fact({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex flex-col">
      <span className="label">{k}</span>
      <span className="num text-[11px] truncate" title={v}>
        {v}
      </span>
    </div>
  );
}

function NoteCard({
  title,
  body,
  testId,
  kind,
}: {
  title: string;
  body: string;
  testId: string;
  kind: 'warn' | 'neutral';
}) {
  return (
    <div className="border border-line p-2" data-testid={testId}>
      <h4 className="label m-0 mb-1" style={kind === 'warn' ? { color: 'var(--nd-warning)' } : undefined}>
        {title}
      </h4>
      <p className="m-0 text-[11px] text-ink2" style={{ whiteSpace: 'pre-wrap' }}>
        {body}
      </p>
    </div>
  );
}