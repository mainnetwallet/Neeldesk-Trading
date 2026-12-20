import { useCallback, useEffect, useMemo, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { MeetingView, TranscriptEntry } from '../types';
import type { RouteName } from '../lib/router';
import { formatClock, formatDateTime } from '../lib/time';
import { formatFixed, formatInt, formatRatio } from '../lib/decimal';
import { Bar, EmptyState, ErrorState, LoadingState, Panel, SideTag, Tag } from '../components/primitives';

type State = 'loading' | 'ready' | 'empty' | 'error';

export interface MeetingsPageProps {
  meetingId: string | null;
  onNavigate: (route: RouteName, ...params: string[]) => void;
}

const STATUS_KIND: Record<string, 'long' | 'short' | 'warn' | 'neutral'> = {
  COMPLETED: 'long',
  REJECTED: 'short',
  EXPIRED: 'warn',
  ABORTED: 'short',
  RUNNING: 'neutral',
};

/**
 * Meetings — list + detail.
 *
 * The detail view shows the FULL transcript with every agent's payload (pretty-printed
 * JSON, collapsed per entry), all votes with PRE→FINAL change markers, the Critic
 * verdict/pre-mortem, the meeting outcome and the token cost.
 */
export function MeetingsPage({ meetingId, onNavigate }: MeetingsPageProps) {
  const [list, setList] = useState<MeetingView[]>([]);
  const [listState, setListState] = useState<State>('loading');
  const [listError, setListError] = useState<string | null>(null);
  const [detail, setDetail] = useState<MeetingView | null>(null);
  const [detailState, setDetailState] = useState<State>('loading');
  const [detailError, setDetailError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<string>('');

  const loadList = useCallback(async (signal?: AbortSignal) => {
    setListState('loading');
    try {
      const res = await api.meetings(50, statusFilter || undefined, signal);
      setList(res.meetings);
      setListState(res.meetings.length === 0 ? 'empty' : 'ready');
      setListError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setListError(errorMessage(e));
      setListState('error');
    }
  }, [statusFilter]);

  useEffect(() => {
    const ac = new AbortController();
    void loadList(ac.signal);
    return () => ac.abort();
  }, [loadList]);

  useEffect(() => {
    if (!meetingId) {
      setDetail(null);
      setDetailState('ready');
      return;
    }
    const ac = new AbortController();
    setDetailState('loading');
    void (async () => {
      try {
        const res = await api.meeting(meetingId, ac.signal);
        setDetail(res);
        setDetailState('ready');
        setDetailError(null);
      } catch (e) {
        if (ac.signal.aborted) return;
        setDetailError(errorMessage(e));
        setDetailState('error');
      }
    })();
    return () => ac.abort();
  }, [meetingId]);

  return (
    <div className="h-full min-h-0 p-1 grid gap-1" style={{ gridTemplateColumns: 'minmax(0, 340px) minmax(0, 1fr)' }}>
      {/* List */}
      <Panel
        title="Meetings"
        subtitle={list.length > 0 ? `${list.length} shown` : undefined}
        state={listState}
        errorText={listError}
        emptyText="No meetings recorded"
        onRetry={() => void loadList()}
        testId="panel-meetings-list"
        bodyClassName="flex flex-col"
        aside={
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            aria-label="Filter meetings by status"
            data-testid="meeting-status-filter"
          >
            <option value="">all</option>
            <option value="COMPLETED">COMPLETED</option>
            <option value="REJECTED">REJECTED</option>
            <option value="EXPIRED">EXPIRED</option>
          </select>
        }
      >
        <div className="flex-1 min-h-0 overflow-y-auto panel-scroll">
          {listState === 'loading' ? <LoadingState label="Loading meetings" /> : null}
          {listState === 'error' ? <ErrorState label={listError ?? 'Failed'} onRetry={() => void loadList()} /> : null}
          {listState === 'empty' ? <EmptyState label="No meetings recorded" /> : null}
          {list.map((m) => {
            const selected = m.meeting_id === meetingId;
            const finalVotes = m.votes.filter((v) => v.phase === 'FINAL');
            const shifted = m.votes.filter((v) => v.phase === 'FINAL' && v.changed_from_pre_vote).length;
            return (
              <button
                key={m.meeting_id}
                type="button"
                onClick={() => onNavigate('meetings', m.meeting_id)}
                className={`w-full text-left px-2 py-1 border-b border-line bg-transparent ${
                  selected ? 'row-selected' : 'hover:bg-[var(--nd-hover)]'
                }`}
                aria-pressed={selected}
                data-testid={`meeting-item-${m.meeting_id}`}
              >
                <span className="flex items-center gap-1.5">
                  <span className="num text-[11px] text-ink">{m.symbol}</span>
                  <Tag kind="neutral" title="deterministic setup that triggered the meeting">
                    {m.setup}
                  </Tag>
                  <Tag kind={STATUS_KIND[m.status] ?? 'neutral'}>{m.status}</Tag>
                  {m.decision ? (
                    m.decision === 'NO_TRADE' ? (
                      <Tag kind="neutral">NO_TRADE</Tag>
                    ) : (
                      <SideTag side={m.decision} />
                    )
                  ) : null}
                  <span className="label-b ml-auto">{formatClock(m.started_at)}</span>
                </span>
                <span className="flex items-center gap-2 mt-0.5">
                  <span className="label-b text-ink3" title="final votes for the active direction / total voters">
                    votes {finalVotes.filter((v) => v.direction === m.decision).length}/4
                  </span>
                  {shifted > 0 ? (
                    <span className="label-b" style={{ color: 'var(--nd-warning)' }} title="voters that changed from pre-vote">
                      {shifted} shifted
                    </span>
                  ) : null}
                  <span className="label-b text-ink3 ml-auto" title="LLM token cost for this meeting">
                    ${formatFixed(m.token_cost_usd, { dp: 4 })}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      </Panel>

      {/* Detail */}
      {meetingId ? (
        <MeetingDetail
          meeting={detail}
          state={detailState}
          error={detailError}
          onRetry={() => {
            const ac = new AbortController();
            void (async () => {
              setDetailState('loading');
              try {
                setDetail(await api.meeting(meetingId, ac.signal));
                setDetailState('ready');
              } catch (e) {
                setDetailError(errorMessage(e));
                setDetailState('error');
              }
            })();
          }}
        />
      ) : (
        <Panel title="Meeting detail" state="empty" emptyText="Select a meeting to read the full transcript" testId="panel-meeting-detail">
          <EmptyState label="Select a meeting to read the full transcript" />
        </Panel>
      )}
    </div>
  );
}

function MeetingDetail({
  meeting,
  state,
  error,
  onRetry,
}: {
  meeting: MeetingView | null;
  state: State;
  error: string | null;
  onRetry: () => void;
}) {
  const [expanded, setExpanded] = useState<number[]>([]);
  const [showAllPayloads, setShowAllPayloads] = useState(false);

  const preByRole = useMemo(() => {
    const map = new Map<string, MeetingView['votes'][number]>();
    meeting?.votes.filter((v) => v.phase === 'PRE').forEach((v) => map.set(v.role, v));
    return map;
  }, [meeting]);

  if (state === 'loading') {
    return (
      <Panel title="Meeting detail" state="loading" testId="panel-meeting-detail">
        <LoadingState label="Loading transcript" />
      </Panel>
    );
  }
  if (state === 'error' || !meeting) {
    return (
      <Panel title="Meeting detail" state="error" errorText={error ?? undefined} onRetry={onRetry} testId="panel-meeting-detail">
        <ErrorState label={error ?? 'Failed to load the meeting'} onRetry={onRetry} />
      </Panel>
    );
  }

  const finalVotes = meeting.votes.filter((v) => v.phase === 'FINAL');
  const criticEntry = meeting.transcript.find((t) => t.role === 'critic');
  const criticVerdict = (criticEntry?.payload as { verdict?: string } | undefined)?.verdict ?? null;
  const headTraderPlan = meeting.transcript.find((t) => t.role === 'head_trader' && t.phase === 'PLAN');

  return (
    <Panel
      title={`Meeting ${meeting.meeting_id}`}
      subtitle={`${meeting.symbol} · ${meeting.setup} · ${meeting.regime} · ${meeting.trigger_kind} ${meeting.trigger_timeframe}`}
      state="ready"
      testId="panel-meeting-detail"
      bodyClassName="overflow-y-auto panel-scroll"
      aside={
        <span className="flex items-center gap-1.5">
          <Tag kind={STATUS_KIND[meeting.status] ?? 'neutral'}>{meeting.status}</Tag>
          {meeting.decision ? (
            meeting.decision === 'NO_TRADE' ? <Tag kind="neutral">NO_TRADE</Tag> : <SideTag side={meeting.decision} />
          ) : null}
          <span className="label-b" title="news provider status">
            news:{meeting.news_status}
          </span>
        </span>
      }
    >
      <div className="p-2 flex flex-col gap-3">
        {/* Header facts */}
        <section className="grid grid-cols-2 gap-x-4 gap-y-0.5">
          <Fact k="decision" v={meeting.decision ?? 'n/a'} />
          <Fact k="decision reason" v={meeting.decision_reason ?? 'n/a'} />
          <Fact k="plan" v={meeting.plan_id ?? 'no plan'} />
          <Fact k="rejected reason" v={meeting.rejected_reason ?? '—'} />
          <Fact k="started" v={formatDateTime(meeting.started_at)} />
          <Fact k="deadline" v={formatDateTime(meeting.deadline_at)} />
          <Fact k="completed" v={meeting.completed_at ? formatDateTime(meeting.completed_at) : 'not completed'} />
          <Fact k="decision id" v={meeting.decision_id} />
          <Fact k="tokens in" v={formatInt(meeting.tokens_in)} />
          <Fact k="tokens out" v={formatInt(meeting.tokens_out)} />
          <Fact k="token cost" v={`$${formatFixed(meeting.token_cost_usd, { dp: 4 })}`} />
          <Fact k="transcript entries" v={formatInt(meeting.transcript.length)} />
        </section>

        {/* Votes with pre→final change markers */}
        <section>
          <h3 className="label m-0 mb-1">Votes · pre-vote → final-vote</h3>
          <table className="dtable" data-testid="votes-table">
            <thead>
              <tr>
                <th>role</th>
                <th>pre-vote</th>
                <th>final</th>
                <th>shift</th>
                <th className="text-right">confidence</th>
                <th>reason</th>
              </tr>
            </thead>
            <tbody>
              {finalVotes.map((v) => {
                const pre = preByRole.get(v.role);
                const changed = v.changed_from_pre_vote || (pre !== undefined && pre.direction !== v.direction);
                return (
                  <tr key={`${v.role}-final`} data-testid={`vote-${v.role}`}>
                    <td className="text-ink">{v.role}</td>
                    <td>
                      {pre ? (
                        pre.direction === 'NO_TRADE' ? (
                          <Tag kind="neutral">NO_TRADE</Tag>
                        ) : (
                          <Tag kind={pre.direction === 'LONG' ? 'long' : 'short'}>{pre.direction}</Tag>
                        )
                      ) : (
                        <span className="label-b text-ink3">none</span>
                      )}
                    </td>
                    <td>
                      {v.direction === 'NO_TRADE' ? (
                        <Tag kind="neutral">NO_TRADE</Tag>
                      ) : (
                        <Tag kind={v.direction === 'LONG' ? 'long' : 'short'}>{v.direction}</Tag>
                      )}
                    </td>
                    <td>
                      {changed ? (
                        <span className="label-b" style={{ color: 'var(--nd-warning)' }} data-testid={`vote-changed-${v.role}`}>
                          ⇄ CHANGED
                        </span>
                      ) : (
                        <span className="label-b text-ink3">held</span>
                      )}
                    </td>
                    <td className="text-right">
                      <span className="flex items-center justify-end gap-1">
                        <span style={{ width: 36 }}>
                          <Bar ratio={v.confidence} color="var(--nd-accent)" height={5} />
                        </span>
                        <span className="num text-[11px]">{formatRatio(v.confidence, 2)}</span>
                      </span>
                    </td>
                    <td className="text-ink2" style={{ whiteSpace: 'normal' }}>
                      {v.reason}
                    </td>
                  </tr>
                );
              })}
              {finalVotes.length === 0 ? (
                <tr>
                  <td colSpan={6} className="text-ink3">
                    No final votes recorded (meeting may have aborted before phase 3).
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </section>

        {/* Critic veto */}
        <section
          className="p-2 border"
          style={{
            borderColor: criticVerdict === 'VETO' ? 'var(--nd-short)' : 'var(--nd-border)',
            background: criticVerdict === 'VETO' ? 'color-mix(in srgb, var(--nd-short) 8%, transparent)' : 'transparent',
          }}
          data-testid="critic-section"
        >
          <h3 className="label m-0 mb-1">Critic · pre-mortem &amp; veto gate</h3>
          <p className="m-0 text-[11px]">
            verdict:{' '}
            <span
              className="num font-semibold"
              style={{ color: criticVerdict === 'VETO' ? 'var(--nd-short)' : criticVerdict ? 'var(--nd-long)' : 'var(--nd-text-muted)' }}
              data-testid="critic-verdict"
            >
              {criticVerdict ?? 'not recorded'}
            </span>
          </p>
          <p className="m-0 mt-1 text-[11px] text-ink2" style={{ whiteSpace: 'pre-wrap' }}>
            {criticEntry?.summary ?? 'No pre-mortem recorded.'}
          </p>
          {criticEntry ? (
            <pre className="mt-1 m-0 text-[10.5px] num text-ink2 overflow-x-auto" data-testid="critic-payload">
              {JSON.stringify(criticEntry.payload, null, 2)}
            </pre>
          ) : null}
        </section>

        {/* Head trader plan */}
        {headTraderPlan ? (
          <section>
            <h3 className="label m-0 mb-1">Head Trader · TradePlan</h3>
            <p className="m-0 text-[11px] text-ink2">{headTraderPlan.summary}</p>
            <pre className="mt-1 m-0 text-[10.5px] num text-ink2 overflow-x-auto" data-testid="plan-payload">
              {JSON.stringify(headTraderPlan.payload, null, 2)}
            </pre>
          </section>
        ) : null}

        {/* Full transcript: every agent payload */}
        <section>
          <div className="flex items-center justify-between">
            <h3 className="label m-0">Full transcript · every agent payload</h3>
            <button type="button" className="btn" onClick={() => setShowAllPayloads((v) => !v)} data-testid="toggle-payloads">
              {showAllPayloads ? 'Collapse all' : 'Expand all'}
            </button>
          </div>
          <div className="mt-1 flex flex-col">
            {meeting.transcript.map((entry: TranscriptEntry) => {
              const isOpen = showAllPayloads || expanded.includes(entry.seq);
              return (
                <div key={entry.seq} className="border border-line mb-1" data-testid={`transcript-${entry.seq}`}>
                  <button
                    type="button"
                    className="w-full flex items-center gap-2 px-2 py-1 bg-panel-raised border-0 text-left"
                    onClick={() =>
                      setExpanded((prev) => (prev.includes(entry.seq) ? prev.filter((s) => s !== entry.seq) : [...prev, entry.seq]))
                    }
                    aria-expanded={isOpen}
                  >
                    <span className="num text-[10.5px] text-ink3 w-[26px]">#{entry.seq}</span>
                    <span className="label-b text-ink">{entry.role}</span>
                    <Tag kind="neutral">{entry.phase}</Tag>
                    {entry.round > 0 ? <span className="label-b">round {entry.round}</span> : null}
                    <span className="label-b ml-auto">{formatClock(entry.at)}</span>
                    <span className="label-b" aria-hidden="true">
                      {isOpen ? '▾' : '▸'}
                    </span>
                  </button>
                  <div className="px-2 py-1">
                    <p className="m-0 text-[11px] text-ink2">{entry.summary}</p>
                    {isOpen ? (
                      <pre
                        className="mt-1 m-0 text-[10.5px] num text-ink2 overflow-x-auto"
                        style={{ maxHeight: 320, overflowY: 'auto' }}
                        data-testid={`transcript-payload-${entry.seq}`}
                      >
                        {JSON.stringify(entry.payload, null, 2)}
                      </pre>
                    ) : null}
                  </div>
                </div>
              );
            })}
            {meeting.transcript.length === 0 ? <EmptyState label="Transcript is empty" /> : null}
          </div>
        </section>
      </div>
    </Panel>
  );
}

function Fact({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-baseline gap-2 min-w-0">
      <span className="label shrink-0">{k}</span>
      <span className="num text-[11px] truncate" title={v}>
        {v}
      </span>
    </div>
  );
}