import { useCallback, useEffect, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { AgentScore, ChallengerRule, PlaybookResponse, PlaybookSetup, ReviewObservation, SetupId } from '../types';
import { SAMPLE_SIZE_FLOOR, formatFixed, formatInt, formatPct, formatRatio } from '../lib/decimal';
import { formatDateTime } from '../lib/time';
import { Bar, EmptyState, ErrorState, LoadingState, Panel, Tag } from '../components/primitives';
import { SETUP_META, SETUP_ORDER } from '../lib/theme';

type State = 'loading' | 'ready' | 'empty' | 'error';

/**
 * Playbook — setup cards S0–S4 (+ AGENT), challenger rules with promote/rollback,
 * Reviewer observations and the agent score table.
 *
 * Promote and rollback are shown as explicit controls; the actions themselves belong to
 * the Reviewer pipeline, so the buttons state the precondition (≥30 supporting trades and
 * PAPER challenger validation) and are disabled with a reason when it is not met.
 */
export function PlaybookPage() {
  const [data, setData] = useState<PlaybookResponse | null>(null);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<{ id: string; action: 'promote' | 'rollback' } | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setState('loading');
    try {
      const res = await api.playbook(signal);
      setData(res);
      setState(res.setups.length === 0 ? 'empty' : 'ready');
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

  const setups = data?.setups ?? [];
  const ordered = SETUP_ORDER.map((id) => setups.find((s) => s.setup === id)).filter(Boolean) as PlaybookSetup[];
  const extra = setups.filter((s) => !(s.setup in SETUP_META));

  return (
    <div className="h-full min-h-0 overflow-y-auto panel-scroll p-1 flex flex-col gap-1" data-testid="playbook-page">
      {state === 'loading' && !data ? (
        <LoadingState label="Loading playbook" />
      ) : state === 'error' ? (
        <ErrorState label={error ?? 'Failed to load playbook'} onRetry={() => void load()} />
      ) : state === 'empty' ? (
        <EmptyState label="No playbook entries" />
      ) : data ? (
        <>
          {/* Setup cards */}
          <Panel
            title="Setup cards"
            subtitle="S0 listed apart from S1–S4 · AGENT is discretionary"
            state="ready"
            testId="panel-setups"
            bodyClassName="p-2 overflow-x-auto"
            aside={
              <span className="label-b" title="Baseline risk per trade (percent of book equity)">
                risk S0 0.2% · S1–S4 0.5%
              </span>
            }
          >
            <div className="grid gap-2" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))' }}>
              {[...ordered, ...extra].map((s) => (
                <SetupCard key={s.setup} setup={s} />
              ))}
            </div>
          </Panel>

          {/* Challenger rules */}
          <Panel
            title="Challenger rules"
            subtitle="promote / rollback — requires ≥30 supporting trades on the PAPER challenger"
            state="ready"
            testId="panel-challengers"
            bodyClassName="p-2"
          >
            {(data.challenger_rules ?? []).length === 0 ? (
              <EmptyState label="No challenger rules proposed" />
            ) : (
              <div className="flex flex-col gap-2">
                {data.challenger_rules.map((c) => (
                  <ChallengerRow
                    key={c.id}
                    rule={c}
                    pending={pending}
                    onPromote={() => setPending({ id: c.id, action: 'promote' })}
                    onRollback={() => setPending({ id: c.id, action: 'rollback' })}
                    onClear={() => setPending(null)}
                  />
                ))}
              </div>
            )}
          </Panel>

          {/* Reviewer observations */}
          <Panel
            title="Reviewer observations"
            subtitle="every observation carries its own sample size"
            state="ready"
            testId="panel-observations"
            bodyClassName="p-0 overflow-x-auto"
          >
            {(data.review_observations ?? []).length === 0 ? (
              <EmptyState label="No observations filed" />
            ) : (
              <table className="dtable" data-testid="observations-table">
                <thead>
                  <tr>
                    <th>created</th>
                    <th>scope</th>
                    <th>setup</th>
                    <th>symbol</th>
                    <th>plan</th>
                    <th className="text-right">sample</th>
                    <th>observation</th>
                  </tr>
                </thead>
                <tbody>
                  {data.review_observations.map((o: ReviewObservation) => (
                    <tr key={o.id} data-testid={`observation-${o.id}`}>
                      <td className="num text-[11px] text-ink2">{formatDateTime(o.created_at)}</td>
                      <td>
                        <Tag kind="neutral">{o.scope}</Tag>
                      </td>
                      <td className="num text-[11px]">{o.setup ?? '—'}</td>
                      <td className="num text-[11px]">{o.symbol ?? '—'}</td>
                      <td className="num text-[11px] text-ink3">{o.plan_id ?? '—'}</td>
                      <td className="text-right">
                        <Tag kind={o.sample_size >= SAMPLE_SIZE_FLOOR ? 'long' : 'warn'}>{formatInt(o.sample_size)}</Tag>
                      </td>
                      <td className="text-ink2" style={{ whiteSpace: 'normal', maxWidth: 640 }}>
                        {o.observation}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Panel>

          {/* Agent scores */}
          <Panel
            title="Agent scores"
            subtitle="vote accuracy, Brier score and confidence calibration bucket"
            state="ready"
            testId="panel-agent-scores"
            bodyClassName="p-0 overflow-x-auto"
          >
            {(data.agent_scores ?? []).length === 0 ? (
              <EmptyState label="No agent scores yet" />
            ) : (
              <table className="dtable" data-testid="agent-scores-table">
                <thead>
                  <tr>
                    <th>role</th>
                    <th className="text-right">trades</th>
                    <th className="text-right">correct</th>
                    <th className="text-right">accuracy</th>
                    <th>accuracy bar</th>
                    <th className="text-right" title="Brier score: lower is better calibrated">
                      brier
                    </th>
                    <th>confidence bucket</th>
                  </tr>
                </thead>
                <tbody>
                  {data.agent_scores.map((a: AgentScore) => (
                    <tr key={a.role} data-testid={`agent-score-${a.role}`}>
                      <td className="text-ink">{a.role}</td>
                      <td className="text-right num text-[11px]">{formatInt(a.trades)}</td>
                      <td className="text-right num text-[11px]">{formatInt(a.correct)}</td>
                      <td className="text-right">
                        <span className="num text-[11px]" data-na={a.accuracy === null ? 'true' : 'false'}>
                          {a.accuracy === null ? 'n/a' : formatRatio(a.accuracy, 3)}
                        </span>
                      </td>
                      <td style={{ width: 120 }}>
                        <Bar
                          ratio={a.accuracy ?? 0}
                          color={a.accuracy !== null && a.accuracy >= 0.5 ? 'var(--nd-long)' : 'var(--nd-short)'}
                          height={5}
                          title={a.accuracy === null ? 'no sample' : `${formatPct(a.accuracy * 100, 1, false)} accuracy`}
                        />
                      </td>
                      <td className="text-right">
                        <span className="num text-[11px] text-ink2">{a.brier === null ? 'n/a' : formatRatio(a.brier, 3)}</span>
                      </td>
                      <td className="num text-[11px] text-ink2">{a.confidence_bucket}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Panel>
        </>
      ) : null}
    </div>
  );
}

function SetupCard({ setup }: { setup: PlaybookSetup }) {
  const meta = SETUP_META[setup.setup] ?? { name: 'Custom setup', separate: false };
  const ok = setup.stats.sample_size_ok;
  return (
    <div
      className="border border-line p-2 flex flex-col gap-1"
      data-testid={`setup-card-${setup.setup}`}
      data-separate={setup.setup === 'S0' || setup.setup === 'AGENT' ? 'true' : 'false'}
    >
      <div className="flex items-center gap-1.5">
        <span className="num text-[13px] text-ink">{setup.setup}</span>
        <span className="label-b text-ink2 truncate" title={meta.name}>
          {setup.title}
        </span>
        <Tag kind={setup.enabled ? 'long' : 'neutral'} title={setup.enabled ? 'enabled' : 'disabled'}>
          {setup.enabled ? 'ON' : 'OFF'}
        </Tag>
      </div>
      <div className="flex items-center gap-1.5">
        {setup.long_only ? <Tag kind="neutral">LONG ONLY</Tag> : <Tag kind="neutral">LONG/SHORT</Tag>}
        <span className="label-b" title="Regime in which the setup applies">
          {setup.regime}
        </span>
      </div>
      <p className="m-0 text-[11px] text-ink2">
        <span className="label">trigger · </span>
        {setup.trigger}
      </p>
      <p className="m-0 text-[11px] text-ink2">
        <span className="label">benchmark stop · </span>
        {setup.benchmark_stop}
      </p>
      <p className="m-0 text-[11px] text-ink2">
        <span className="label">baseline risk · </span>
        <span className="num">{formatPct(setup.risk_pct, 2, false)}</span> of book equity per trade
      </p>
      <div className="flex items-center gap-2 mt-auto pt-1 border-t border-line">
        <span className="flex items-baseline gap-1">
          <span className="label">trades</span>
          <span className="num text-[11px]">{formatInt(setup.stats.trades)}</span>
        </span>
        <span className="flex items-baseline gap-1">
          <span className="label">expectancy</span>
          <span className="num text-[11px]" data-testid={`setup-expectancy-${setup.setup}`} data-na={!ok || setup.stats.expectancy_r === null ? 'true' : 'false'}>
            {!ok || setup.stats.expectancy_r === null ? 'n/a' : `${formatRatio(setup.stats.expectancy_r, 2)}R`}
          </span>
        </span>
        <Tag kind={ok ? 'long' : 'warn'} title={`sample size gate (${SAMPLE_SIZE_FLOOR} closed trades)`}>
          {ok ? 'sample ok' : `${formatInt(setup.stats.trades)}/${SAMPLE_SIZE_FLOOR}`}
        </Tag>
      </div>
    </div>
  );
}

function ChallengerRow({
  rule,
  pending,
  onPromote,
  onRollback,
  onClear,
}: {
  rule: ChallengerRule;
  pending: { id: string; action: 'promote' | 'rollback' } | null;
  onPromote: () => void;
  onRollback: () => void;
  onClear: () => void;
}) {
  const isPending = pending?.id === rule.id;
  const enough = rule.supporting_trades >= SAMPLE_SIZE_FLOOR;
  const statusKind = rule.status === 'PROMOTED' ? 'long' : rule.status === 'ROLLED_BACK' ? 'short' : 'warn';
  const baseline = rule.baseline_stats as { expectancy_r?: number; trades?: number };
  const challenger = rule.challenger_stats as { expectancy_r?: number; trades?: number };

  return (
    <div className="border border-line p-2" data-testid={`challenger-${rule.id}`}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className="num text-[11px] text-ink">{rule.id}</span>
        <span className="label-b" title="rule version">
          v{rule.version}
        </span>
        <Tag kind={statusKind}>{rule.status}</Tag>
        <span className="label-b" title="supporting closed trades">
          supporting trades {formatInt(rule.supporting_trades)}
        </span>
        <span className="label-b ml-auto" title="created">
          {formatDateTime(rule.created_at)}
        </span>
      </div>
      <p className="m-0 mt-1 text-[11px] text-ink2">{rule.description}</p>

      <div className="grid grid-cols-2 gap-3 mt-1">
        <div>
          <span className="label">baseline stats</span>
          <div className="flex items-center gap-2">
            <span className="num text-[11px]">n {formatInt(baseline.trades ?? null)}</span>
            <span className="num text-[11px]">
              exp {baseline.expectancy_r === undefined || baseline.expectancy_r === null ? 'n/a' : `${formatRatio(baseline.expectancy_r, 2)}R`}
            </span>
          </div>
        </div>
        <div>
          <span className="label">challenger stats</span>
          <div className="flex items-center gap-2">
            <span className="num text-[11px]">n {formatInt(challenger.trades ?? null)}</span>
            <span
              className="num text-[11px]"
              style={{
                color:
                  challenger.expectancy_r !== undefined && baseline.expectancy_r !== undefined && challenger.expectancy_r !== null && baseline.expectancy_r !== null
                    ? challenger.expectancy_r > baseline.expectancy_r
                      ? 'var(--nd-long)'
                      : 'var(--nd-short)'
                    : undefined,
              }}
            >
              exp {challenger.expectancy_r === undefined || challenger.expectancy_r === null ? 'n/a' : `${formatRatio(challenger.expectancy_r, 2)}R`}
            </span>
          </div>
        </div>
      </div>

      <div className="flex items-center gap-2 mt-2">
        {rule.status === 'PAPER_CHALLENGER' ? (
          <>
            <button
              type="button"
              className="btn btn-ok"
              disabled={!enough}
              title={enough ? 'Promote this challenger to the live rule set' : `Needs ${SAMPLE_SIZE_FLOOR} supporting closed trades (has ${rule.supporting_trades})`}
              onClick={onPromote}
              data-testid={`promote-${rule.id}`}
            >
              Promote
            </button>
            <button
              type="button"
              className="btn"
              title="Discard the challenger and keep the baseline"
              onClick={onRollback}
              data-testid={`rollback-${rule.id}`}
            >
              Roll back
            </button>
          </>
        ) : rule.status === 'PROMOTED' ? (
          <button
            type="button"
            className="btn"
            title="Instant rollback to the previous baseline"
            onClick={onRollback}
            data-testid={`rollback-${rule.id}`}
          >
            Roll back (instant)
          </button>
        ) : (
          <span className="label-b text-ink3">
            rolled back {rule.rolled_back_at ? formatDateTime(rule.rolled_back_at) : ''}
          </span>
        )}
        {!enough && rule.status === 'PAPER_CHALLENGER' ? (
          <span className="label-b" style={{ color: 'var(--nd-warning)' }}>
            promote disabled: {rule.supporting_trades}/{SAMPLE_SIZE_FLOOR} supporting trades
          </span>
        ) : null}
      </div>

      {isPending ? (
        <div
          className="mt-1 p-1 border"
          style={{ borderColor: 'var(--nd-warning)', background: 'color-mix(in srgb, var(--nd-warning) 8%, transparent)' }}
          role="status"
          data-testid={`challenger-confirm-${rule.id}`}
        >
          <p className="m-0 text-[11px]">
            {pending.action === 'promote'
              ? 'Promotion applies the challenger rule to the active paper rule set and keeps this rule version for rollback.'
              : 'Rollback restores the previous baseline immediately and marks this rule version as rolled back.'}{' '}
            Rule changes are applied by the Reviewer pipeline, which owns rule versioning.
          </p>
          <div className="flex items-center gap-1 mt-1">
            <button type="button" className="btn" onClick={onClear} data-testid={`challenger-cancel-${rule.id}`}>
              Close
            </button>
            <span className="label-b text-ink3">
              requested {pending.action} for {rule.id} — no client-side mutation is performed
            </span>
          </div>
        </div>
      ) : null}
    </div>
  );
}