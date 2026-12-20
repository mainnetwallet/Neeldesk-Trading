import { useCallback, useEffect, useMemo, useState } from 'react';
import { api, errorMessage } from '../api/client';
import type { AgentEvent, AgentRow, AgentsResponse } from '../types';
import type { RouteName } from '../lib/router';
import { ageSeconds, formatAge, formatClock } from '../lib/time';
import { formatInt } from '../lib/decimal';
import { EmptyState, Panel, Tag } from '../components/primitives';

export interface AgentsPageProps {
  onNavigate: (route: RouteName, ...params: string[]) => void;
}

/** How often the roster and feed are refreshed. */
const POLL_MS = 2_000;
/** Older than this without a successful poll and the panels are marked stale. */
const STALE_MS = 3 * POLL_MS + 1_000;

const STATUS_LABEL: Record<string, string> = {
  working: 'working',
  waiting: 'waiting',
  idle: 'idle',
  error: 'error',
};

const KIND_MARK: Record<string, { mark: string; color: string; label: string }> = {
  start: { mark: '▶', color: 'var(--nd-accent)', label: 'started' },
  done: { mark: '✓', color: 'var(--nd-long)', label: 'finished' },
  error: { mark: '✕', color: 'var(--nd-short)', label: 'failed' },
  note: { mark: '•', color: 'var(--nd-text-secondary)', label: 'said' },
};

/**
 * Agents: one card per desk agent (what it is doing right now, what it did last) and a
 * live activity feed underneath. Data comes from `GET /api/agents`, polled every
 * {@link POLL_MS} ms; a failed poll keeps the last good data on screen and marks it
 * stale instead of blanking the page.
 */
export function AgentsPage({ onNavigate }: AgentsPageProps) {
  const [data, setData] = useState<AgentsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [lastOk, setLastOk] = useState<number | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const [selected, setSelected] = useState<string | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const res = await api.agents(150, signal);
      setData(res);
      setError(null);
      setLastOk(Date.now());
    } catch (e) {
      if (signal?.aborted) return;
      setError(errorMessage(e));
    }
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    void load(ac.signal);
    const poll = window.setInterval(() => void load(ac.signal), POLL_MS);
    const tick = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => {
      ac.abort();
      window.clearInterval(poll);
      window.clearInterval(tick);
    };
  }, [load]);

  const agents = data?.agents ?? [];
  const names = useMemo(() => new Map(agents.map((a) => [a.role, a.name])), [agents]);
  const events = useMemo(
    () => (data?.events ?? []).filter((e) => selected === null || e.role === selected),
    [data, selected],
  );

  const stale = lastOk !== null && now - lastOk > STALE_MS;
  const working = agents.filter((a) => a.status === 'working').length;
  const waiting = agents.filter((a) => a.status === 'waiting').length;
  const state = data === null ? (error ? 'error' : 'loading') : agents.length === 0 ? 'empty' : 'ready';

  return (
    <div
      className="h-full min-h-0 p-1 grid gap-1 grid-cols-[minmax(0,1fr)_minmax(0,440px)] max-[900px]:grid-cols-1 max-[900px]:h-auto"
      data-testid="page-agents"
    >
      <Panel
        title="Agents"
        subtitle={
          data
            ? `${working} working${waiting > 0 ? ` · ${waiting} waiting` : ''} · ${agents.length} on the desk`
            : undefined
        }
        state={state}
        errorText={error}
        emptyText="The engine is not running, so there are no agents yet"
        onRetry={() => void load()}
        forceStale={stale}
        staleLabel="not updating"
        testId="panel-agents"
        bodyClassName="flex flex-col"
        aside={
          <span className="flex items-center gap-1.5">
            {error && data ? <Tag kind="warn" title={error}>refresh failed</Tag> : null}
            <Tag kind={stale ? 'warn' : 'long'} title="The page refreshes every 2 seconds">
              {stale ? 'paused' : 'live'}
            </Tag>
          </span>
        }
      >
        <div className="flex-1 min-h-0 overflow-y-auto panel-scroll p-1 grid gap-1 grid-cols-1 min-[1100px]:grid-cols-2">
          {agents.map((agent) => (
            <AgentCard
              key={agent.role}
              agent={agent}
              names={names}
              now={now}
              selected={selected === agent.role}
              onSelect={() => setSelected((cur) => (cur === agent.role ? null : agent.role))}
            />
          ))}
        </div>
      </Panel>

      <Panel
        title="Activity"
        subtitle={selected ? `only ${names.get(selected) ?? selected}` : 'all agents'}
        state={data === null ? state : events.length === 0 ? 'empty' : 'ready'}
        errorText={error}
        emptyText={selected ? 'Nothing from this agent yet' : 'No agent activity yet. Agents work when a trade meeting runs'}
        forceStale={stale}
        staleLabel="not updating"
        testId="panel-agent-activity"
        bodyClassName="flex flex-col"
        aside={
          selected ? (
            <button type="button" onClick={() => setSelected(null)} data-testid="agents-show-all">
              show all
            </button>
          ) : null
        }
      >
        <ul className="list-none m-0 p-0 flex-1 min-h-0 overflow-y-auto panel-scroll" aria-live="off">
          {events.map((e) => (
            <EventLine key={e.seq} event={e} name={names.get(e.role) ?? e.role} onNavigate={onNavigate} />
          ))}
        </ul>
        {data !== null && events.length === 0 ? <EmptyState label="No activity to show" /> : null}
      </Panel>
    </div>
  );
}

function AgentCard({
  agent,
  names,
  now,
  selected,
  onSelect,
}: {
  agent: AgentRow;
  /** Role id → display name, to say who an agent is waiting for. */
  names: Map<string, string>;
  now: number;
  selected: boolean;
  onSelect: () => void;
}) {
  const busyFor =
    agent.status === 'working' || agent.status === 'waiting' ? ageSeconds(agent.busy_since, now) : null;
  const waitingFor = agent.waiting_on.map((role) => names.get(role) ?? role);
  const lastAge = ageSeconds(agent.last_at, now);
  const tokens = agent.tokens_in + agent.tokens_out;

  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={selected}
      className={`text-left px-2 py-1.5 border border-line bg-transparent ${
        selected ? 'row-selected' : 'hover:bg-[var(--nd-hover)]'
      }`}
      data-testid={`agent-card-${agent.role}`}
      data-status={agent.status}
    >
      <span className="flex items-center gap-1.5">
        <span className="agent-dot" data-status={agent.status} aria-hidden="true" />
        <span className="text-[12px] text-ink truncate">{agent.name}</span>
        <Tag
          kind={
            agent.status === 'working'
              ? 'paper'
              : agent.status === 'waiting'
                ? 'warn'
                : agent.status === 'error'
                  ? 'short'
                  : 'neutral'
          }
          title={agent.job}
        >
          {STATUS_LABEL[agent.status] ?? agent.status}
        </Tag>
        {busyFor !== null ? <span className="label-b ml-auto num">{formatAge(busyFor)}</span> : null}
      </span>

      {agent.status === 'waiting' ? (
        <span className="block mt-0.5 text-[11.5px] text-ink" data-testid={`agent-waiting-${agent.role}`}>
          Waiting for {waitingFor.join(', ')}
          {agent.symbol ? <span className="num text-ink2"> · {agent.symbol}</span> : null}
        </span>
      ) : agent.status === 'working' ? (
        <span className="block mt-0.5 text-[11.5px] text-ink">
          {agent.task ?? 'working'}
          {agent.symbol ? <span className="num text-ink2"> · {agent.symbol}</span> : null}
        </span>
      ) : agent.last_action ? (
        <span className="block mt-0.5 text-[11.5px] text-ink2">
          {agent.last_action}
          {lastAge !== null ? <span className="label-b"> · {formatAge(lastAge)} ago</span> : null}
        </span>
      ) : (
        <span className="block mt-0.5 text-[11.5px] text-ink3">{agent.job || 'No activity yet'}</span>
      )}

      <span className="flex items-center gap-2 mt-0.5 label-b text-ink3">
        <span title="completed model calls">{formatInt(agent.calls)} calls</span>
        {tokens > 0 ? <span title="tokens in + out">{formatInt(tokens)} tok</span> : null}
        {agent.errors > 0 ? (
          <span style={{ color: 'var(--nd-short)' }} title={agent.last_error ?? undefined}>
            {formatInt(agent.errors)} failed
          </span>
        ) : null}
      </span>
    </button>
  );
}

function EventLine({
  event,
  name,
  onNavigate,
}: {
  event: AgentEvent;
  name: string;
  onNavigate: (route: RouteName, ...params: string[]) => void;
}) {
  const kind = KIND_MARK[event.kind] ?? KIND_MARK.note;
  return (
    <li className="px-2 py-1 border-b border-line" data-testid={`agent-event-${event.seq}`} data-kind={event.kind}>
      <span className="flex items-center gap-1.5">
        <span style={{ color: kind.color }} title={kind.label} aria-label={kind.label}>
          {kind.mark}
        </span>
        <span className="text-[11.5px] text-ink truncate">{name}</span>
        {event.symbol ? <span className="num text-[11px] text-ink2">{event.symbol}</span> : null}
        <span className="label-b ml-auto num">{formatClock(event.at)}</span>
      </span>
      <span className="block mt-0.5 text-[11.5px] text-ink2 break-words">{event.text}</span>
      {event.meeting_id ? (
        <button
          type="button"
          className="mt-0.5 label-b bg-transparent border-0 p-0 underline cursor-pointer text-ink3"
          onClick={() => onNavigate('meetings', event.meeting_id as string)}
        >
          open meeting
        </button>
      ) : null}
    </li>
  );
}
