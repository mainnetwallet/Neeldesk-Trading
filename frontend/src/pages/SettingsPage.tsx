import { useCallback, useEffect, useMemo, useState } from 'react';
import { api, ApiError, errorMessage } from '../api/client';
import type { AlertItem, LogEntry, SettingsResponse } from '../types';
import { formatDateTime } from '../lib/time';
import { formatInt } from '../lib/decimal';
import { EmptyState, ErrorState, LoadingState, Panel, Tag } from '../components/primitives';

type State = 'loading' | 'ready' | 'empty' | 'error';

const LEVEL_KIND: Record<string, 'long' | 'warn' | 'short' | 'neutral'> = {
  DEBUG: 'neutral',
  INFO: 'long',
  WARNING: 'warn',
  ERROR: 'short',
  CRITICAL: 'short',
};

/**
 * Settings — every effective configuration value (secrets masked), the editable
 * non-read-only keys, the config hash, the log viewer and the alerts list with ack.
 */
export function SettingsPage() {
  const [settings, setSettings] = useState<SettingsResponse | null>(null);
  const [state, setState] = useState<State>('loading');
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [saveBusy, setSaveBusy] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [needsReauth, setNeedsReauth] = useState(false);

  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [logsState, setLogsState] = useState<State>('loading');
  const [logsError, setLogsError] = useState<string | null>(null);
  const [logLevel, setLogLevel] = useState('');
  const [logQuery, setLogQuery] = useState('');

  const [alerts, setAlerts] = useState<AlertItem[]>([]);
  const [alertsState, setAlertsState] = useState<State>('loading');
  const [alertsError, setAlertsError] = useState<string | null>(null);

  const loadSettings = useCallback(async (signal?: AbortSignal) => {
    setState('loading');
    try {
      const res = await api.settings(signal);
      setSettings(res);
      setDraft({});
      setState(Object.keys(res.values).length === 0 ? 'empty' : 'ready');
      setError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setError(errorMessage(e));
      setState('error');
    }
  }, []);

  const loadLogs = useCallback(async (level: string, signal?: AbortSignal) => {
    setLogsState('loading');
    try {
      const res = await api.logs(200, level || undefined, signal);
      setLogs(res.entries);
      setLogsState(res.entries.length === 0 ? 'empty' : 'ready');
      setLogsError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setLogsError(errorMessage(e));
      setLogsState('error');
    }
  }, []);

  const loadAlerts = useCallback(async (signal?: AbortSignal) => {
    setAlertsState('loading');
    try {
      const res = await api.alerts(100, signal);
      setAlerts(res.alerts);
      setAlertsState(res.alerts.length === 0 ? 'empty' : 'ready');
      setAlertsError(null);
    } catch (e) {
      if (signal?.aborted) return;
      setAlertsError(errorMessage(e));
      setAlertsState('error');
    }
  }, []);

  useEffect(() => {
    const ac = new AbortController();
    void loadSettings(ac.signal);
    void loadLogs('', ac.signal);
    void loadAlerts(ac.signal);
    return () => ac.abort();
  }, [loadSettings, loadLogs, loadAlerts]);

  useEffect(() => {
    const ac = new AbortController();
    void loadLogs(logLevel, ac.signal);
    return () => ac.abort();
  }, [logLevel, loadLogs]);

  const secretSet = useMemo(() => new Set(settings?.secret_keys ?? []), [settings]);
  const readOnlySet = useMemo(() => new Set(settings?.read_only_keys ?? []), [settings]);

  const changedKeys = Object.keys(draft).filter((k) => draft[k] !== settings?.values[k]);

  const onSave = async () => {
    setSaveBusy(true);
    setSaveError(null);
    setSaveNotice(null);
    setNeedsReauth(false);
    try {
      const payload = Object.fromEntries(changedKeys.map((k) => [k, draft[k]]));
      const res = await api.putSettings(payload);
      setSettings((prev) =>
        prev ? { ...prev, values: { ...prev.values, ...payload }, config_hash: res.config_hash } : prev,
      );
      setDraft({});
      setSaveNotice(
        `Saved ${res.changed.length} key(s). New config hash ${res.config_hash}${
          res.preflight_invalidated ? ' — preflight invalidated, LIVE will be blocked until a new preflight passes.' : ''
        }`,
      );
    } catch (e) {
      if (e instanceof ApiError && e.isReauthRequired) {
        setNeedsReauth(true);
        setSaveError('Re-authentication required before changing settings.');
      } else {
        setSaveError(errorMessage(e));
      }
    } finally {
      setSaveBusy(false);
    }
  };

  const onAck = async (id: number) => {
    try {
      await api.ackAlert(id);
      setAlerts((prev) =>
        prev.map((a) => (a.id === id ? { ...a, acknowledged_at: new Date().toISOString() } : a)),
      );
    } catch (e) {
      setAlertsError(errorMessage(e));
    }
  };

  const filteredLogs = logs.filter(
    (l) =>
      (logQuery === '' ||
        l.message.toLowerCase().includes(logQuery.toLowerCase()) ||
        l.logger.toLowerCase().includes(logQuery.toLowerCase())),
  );

  return (
    <div className="h-full min-h-0 p-1 grid gap-1 overflow-hidden" style={{ gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 1fr)' }}>
      {/* Config */}
      <Panel
        title="Configuration"
        subtitle={settings ? `env ${settings.env} · ${Object.keys(settings.values).length} keys` : undefined}
        state={state}
        errorText={error ?? undefined}
        emptyText="No configuration values returned"
        onRetry={() => void loadSettings()}
        testId="panel-settings"
        bodyClassName="flex flex-col"
        aside={
          settings ? (
            <span className="label-b" title="Hash of the effective configuration; preflight must match it">
              hash {settings.config_hash.slice(0, 12)}…
            </span>
          ) : null
        }
      >
        <div className="flex-1 min-h-0 overflow-y-auto panel-scroll">
          {state === 'loading' ? <LoadingState label="Loading configuration" /> : null}
          {state === 'error' ? <ErrorState label={error ?? 'Failed to load settings'} onRetry={() => void loadSettings()} /> : null}
          {settings ? (
            <table className="dtable" data-testid="settings-table">
              <thead>
                <tr>
                  <th>key</th>
                  <th>value</th>
                  <th>class</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(settings.values)
                  .sort(([a], [b]) => a.localeCompare(b))
                  .map(([key, value]) => {
                    const isSecret = secretSet.has(key);
                    const isReadOnly = readOnlySet.has(key);
                    const isDirty = changedKeys.includes(key);
                    return (
                      <tr key={key} data-testid={`setting-${key}`} className={isDirty ? 'row-selected' : undefined}>
                        <td className="num text-[11px] text-ink">{key}</td>
                        <td>
                          {isSecret || isReadOnly ? (
                            <span className="num text-[11px] text-ink2" data-masked="true" title={isSecret ? 'secret — masked by the backend' : 'read-only key'}>
                              {value || '—'}
                            </span>
                          ) : (
                            <input
                              value={draft[key] ?? value}
                              onChange={(e) => setDraft((d) => ({ ...d, [key]: e.target.value }))}
                              style={{ width: '100%' }}
                              aria-label={`Value for ${key}`}
                              data-testid={`input-${key}`}
                            />
                          )}
                        </td>
                        <td>
                          {isSecret ? (
                            <Tag kind="warn" title="Secret value — never returned in clear text">
                              SECRET
                            </Tag>
                          ) : isReadOnly ? (
                            <Tag kind="neutral" title="Read-only key">
                              READ-ONLY
                            </Tag>
                          ) : (
                            <Tag kind="long" title="Editable">
                              EDITABLE
                            </Tag>
                          )}
                        </td>
                      </tr>
                    );
                  })}
              </tbody>
            </table>
          ) : null}
          {state === 'empty' ? <EmptyState label="No configuration values returned" /> : null}
        </div>

        <div className="border-t border-line px-2 py-1 shrink-0 flex items-center gap-2 flex-wrap">
          <button
            type="button"
            className="btn btn-ok"
            disabled={changedKeys.length === 0 || saveBusy}
            onClick={() => void onSave()}
            data-testid="settings-save"
            title={changedKeys.length === 0 ? 'No changes to save' : `Save ${changedKeys.length} changed key(s)`}
          >
            {saveBusy ? 'Saving…' : `Save ${changedKeys.length > 0 ? changedKeys.length : ''}`}
          </button>
          <button type="button" className="btn" onClick={() => setDraft({})} disabled={changedKeys.length === 0}>
            Discard
          </button>
          {changedKeys.length > 0 ? (
            <span className="label-b" style={{ color: 'var(--nd-warning)' }}>
              unsaved: {changedKeys.join(', ')}
            </span>
          ) : null}
          {needsReauth ? (
            <span className="label-b" style={{ color: 'var(--nd-warning)' }} data-testid="settings-reauth">
              re-authenticate (top bar LIVE gate or sign out and in) to apply changes
            </span>
          ) : null}
          {saveNotice ? (
            <span className="label-b" style={{ color: 'var(--nd-long)' }} role="status" data-testid="settings-notice">
              {saveNotice}
            </span>
          ) : null}
          {saveError ? (
            <span className="label-b" style={{ color: 'var(--nd-short)' }} role="alert" data-testid="settings-error">
              {saveError}
            </span>
          ) : null}
        </div>
      </Panel>

      <div className="flex flex-col gap-1 min-h-0">
        {/* Alerts */}
        <Panel
          title="Alerts"
          subtitle={alerts.length > 0 ? `${alerts.filter((a) => !a.acknowledged_at).length} unacknowledged` : undefined}
          state={alertsState}
          errorText={alertsError}
          emptyText="No alerts"
          onRetry={() => void loadAlerts()}
          testId="panel-alerts"
          bodyClassName="overflow-y-auto panel-scroll"
        >
          {alertsState === 'loading' ? <LoadingState label="Loading alerts" /> : null}
          {alertsState === 'error' ? <ErrorState label={alertsError ?? 'Failed'} onRetry={() => void loadAlerts()} /> : null}
          {alerts.map((a) => (
            <div
              key={a.id}
              className="flex items-start gap-2 px-2 py-1 border-b border-line"
              data-testid={`alert-${a.id}`}
              data-acknowledged={a.acknowledged_at ? 'true' : 'false'}
            >
              <Tag kind={LEVEL_KIND[a.level] ?? 'neutral'}>{a.level}</Tag>
              <div className="min-w-0 flex-1">
                <span className="flex items-center gap-1.5">
                  <span className="num text-[11px] text-ink">{a.code}</span>
                  {a.book ? <Tag kind={a.book === 'LIVE' ? 'live' : 'paper'}>{a.book}</Tag> : null}
                  <span className="label-b ml-auto">{formatDateTime(a.at)}</span>
                </span>
                <p className="m-0 text-[11px] text-ink2" style={{ whiteSpace: 'normal' }}>
                  {a.message}
                </p>
                {a.context && Object.keys(a.context).length > 0 ? (
                  <pre className="m-0 mt-0.5 text-[10px] num text-ink3 overflow-x-auto">{JSON.stringify(a.context)}</pre>
                ) : null}
              </div>
              {a.acknowledged_at ? (
                <span className="label-b text-ink3 shrink-0" title={`acknowledged ${formatDateTime(a.acknowledged_at)}`}>
                  ACKED
                </span>
              ) : (
                <button
                  type="button"
                  className="btn shrink-0"
                  onClick={() => void onAck(a.id)}
                  aria-label={`Acknowledge alert ${a.code}`}
                  data-testid={`ack-${a.id}`}
                >
                  Ack
                </button>
              )}
            </div>
          ))}
          {alertsState === 'empty' ? <EmptyState label="No alerts" /> : null}
        </Panel>

        {/* Logs */}
        <Panel
          title="Logs"
          subtitle={`${filteredLogs.length} of ${logs.length} entries`}
          state={logsState}
          errorText={logsError}
          emptyText="No log entries"
          onRetry={() => void loadLogs(logLevel)}
          testId="panel-logs"
          bodyClassName="flex flex-col"
          aside={
            <span className="flex items-center gap-1">
              <select
                value={logLevel}
                onChange={(e) => setLogLevel(e.target.value)}
                aria-label="Filter logs by level"
                data-testid="log-level"
              >
                <option value="">all levels</option>
                <option value="DEBUG">DEBUG</option>
                <option value="INFO">INFO</option>
                <option value="WARNING">WARNING</option>
                <option value="ERROR">ERROR</option>
                <option value="CRITICAL">CRITICAL</option>
              </select>
              <input
                value={logQuery}
                onChange={(e) => setLogQuery(e.target.value)}
                placeholder="search…"
                style={{ width: 120 }}
                aria-label="Search log messages"
                data-testid="log-search"
              />
            </span>
          }
        >
          <div className="flex-1 min-h-0 overflow-y-auto panel-scroll" data-testid="log-rows">
            {logsState === 'loading' ? <LoadingState label="Loading logs" /> : null}
            {logsState === 'error' ? <ErrorState label={logsError ?? 'Failed'} onRetry={() => void loadLogs(logLevel)} /> : null}
            {filteredLogs.map((l, i) => (
              <div
                key={`${l.at}-${i}`}
                className="flex items-start gap-2 px-2 border-b border-line-soft hover:bg-[var(--nd-hover)]"
                data-testid="log-row"
              >
                <span className="label-b w-[58px] shrink-0 pt-0.5">{formatDateTime(l.at)}</span>
                <span className="w-[52px] shrink-0 pt-0.5">
                  <Tag kind={LEVEL_KIND[l.level] ?? 'neutral'}>{l.level}</Tag>
                </span>
                <span className="num text-[10.5px] text-ink3 w-[150px] shrink-0 truncate pt-0.5" title={l.logger}>
                  {l.logger}
                </span>
                <span className="text-[11px] text-ink2 min-w-0 flex-1" style={{ whiteSpace: 'normal' }}>
                  {l.message}
                  {l.context && Object.keys(l.context).length > 0 ? (
                    <span className="num text-[10px] text-ink3"> {JSON.stringify(l.context)}</span>
                  ) : null}
                </span>
              </div>
            ))}
            {logsState === 'empty' ? <EmptyState label="No log entries" /> : null}
            {logsState === 'ready' && filteredLogs.length === 0 ? <EmptyState label="No log entries match the filter" /> : null}
          </div>
          <div className="border-t border-line px-2 py-0.5 shrink-0">
            <span className="label-b text-ink3">
              {formatInt(logs.length)} entries loaded · level {logLevel || 'all'} · retention is owned by the backend
            </span>
          </div>
        </Panel>
      </div>
    </div>
  );
}