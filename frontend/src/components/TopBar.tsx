import { useEffect, useState } from 'react';
import type { BookState, FeedName, StatusResponse } from '../types';
import { formatFixed, formatPct } from '../lib/decimal';
import { formatAge, formatClock, getDisplayTz, tzAbbrev } from '../lib/time';
import { StatusDot, Tag, signedClassNumber } from './primitives';

const FEEDS: FeedName[] = ['public', 'market', 'private', 'rest'];

export interface TopBarProps {
  status: StatusResponse | null;
  /** Worst feed latency in ms, shown next to the clock. */
  activeBook: 'PAPER' | 'LIVE';
  paperBook: BookState | null;
  liveBook: BookState | null;
  liveAllowed: boolean;
  liveBlockReason: string | null;
  socketStatus: 'idle' | 'connecting' | 'open' | 'closed' | 'error';
  /** True when the LIVE book is enabled — drives the persistent red banner. */
  liveOn: boolean;
  onSelectBook: (book: 'PAPER' | 'LIVE') => void;
  onRequestToggleBook: (book: 'PAPER' | 'LIVE', next: boolean) => void;
  onKillSwitch: () => void;
  killSwitchBusy: boolean;
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  onLogout: () => void;
  onOpenSettings: () => void;
  /** Unacknowledged CRITICAL alerts, surfaced as a badge. */
  criticalAlerts: number;
}

/** The persistent LIVE banner: unmistakable, spans the full width above the top bar. */
export function LiveBanner({ book }: { book: BookState | null }) {
  if (!book?.enabled) return null;
  return (
    <div className="live-banner" data-testid="live-banner" role="alert" aria-live="assertive">
      <span className="animate-ndblink" aria-hidden="true">
        ●
      </span>
      <span>
        LIVE TRADING ENABLED — the agent sizes every trade with NO loss limit; the whole account balance is at
        risk.
      </span>
      <span className="ml-auto num" data-testid="live-banner-equity">
        equity {formatFixed(book.equity, { dp: 2 })} USDT · day pnl {formatFixed(book.day_pnl, { dp: 2, signed: true })}
      </span>
    </div>
  );
}

export function TopBar({
  status,
  activeBook,
  paperBook,
  liveBook,
  liveAllowed,
  liveBlockReason,
  socketStatus,
  liveOn,
  onSelectBook,
  onRequestToggleBook,
  onKillSwitch,
  killSwitchBusy,
  theme,
  onToggleTheme,
  onLogout,
  onOpenSettings,
  criticalAlerts,
}: TopBarProps) {
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    const t = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(t);
  }, []);

  const book = activeBook === 'LIVE' ? liveBook : paperBook;
  const staleFeeds = status ? FEEDS.filter((f) => status.feeds?.[f]?.stale).length : 0;
  const maxLatency = status ? Math.max(...FEEDS.map((f) => status.feeds?.[f]?.latency_ms ?? 0)) : null;
  const paperOn = paperBook?.enabled === true;
  const viewingLive = activeBook === 'LIVE';
  const selectedOn = viewingLive ? liveOn : paperOn;
  // Until /api/status has delivered the books we do not know the state, so the switch must not
  // claim "Start": after a page refresh that label sent a second start to an already-running book.
  const selectedKnown = viewingLive ? true : paperBook != null;
  const killState = status?.kill_switch.state ?? 'IDLE';
  const killActive = killState !== 'IDLE';

  const liveDisabledReason = !liveAllowed
    ? (liveBlockReason ?? 'LIVE is not permitted')
    : liveBook?.enabled
      ? null
      : 'Enabling LIVE requires re-authentication and a confirmation dialog';

  return (
    <header
      className="flex items-center gap-2 px-2 h-9 max-[480px]:h-auto max-[480px]:py-1 shrink-0 border-b border-line bg-panel max-[480px]:flex-wrap max-[480px]:overflow-hidden"
      data-testid="topbar"
      role="banner"
    >
      {/* Wordmark */}
      <div className="flex items-baseline gap-1.5 shrink-0 pr-2">
        <span
          className="text-[14px] font-semibold tracking-[0.14em] text-ink"
          style={{ letterSpacing: '0.14em' }}
          data-testid="wordmark"
        >
          NEELDESK
        </span>
        <span className="label-b text-ink3" title={`code ${status?.code_version ?? 'n/a'} · instance ${status?.instance_id ?? 'n/a'}`}>
          {status?.env ?? '—'}
        </span>
      </div>

      <div className="w-px h-5 bg-line shrink-0" aria-hidden="true" />

      {/* PAPER / LIVE switch pair */}
      <div className="flex items-center gap-1 shrink-0" role="group" aria-label="Book selection">
        <button
          type="button"
          className={`btn ${activeBook === 'PAPER' ? 'btn-ok' : ''}`}
          aria-pressed={activeBook === 'PAPER'}
          onClick={() => onSelectBook('PAPER')}
          data-testid="switch-paper"
          title="PAPER book: simulated fills, conservative latency and book walk"
        >
          PAPER
        </button>
        <button
          type="button"
          className={`btn ${activeBook === 'LIVE' ? 'btn-danger' : ''}`}
          aria-pressed={activeBook === 'LIVE'}
          onClick={() => onSelectBook('LIVE')}
          data-testid="switch-live"
          title={liveDisabledReason ?? 'LIVE book: real funds, no loss limit'}
        >
          LIVE
        </button>
        {/* The switch is only natively disabled while the kill switch is running. When the
            LIVE gate blocks enabling it stays focusable and opens the confirmation dialog,
            which states the reason and shows the /api/live/gate checks plus the PAPER
            evidence — the operator must be able to read why LIVE is unavailable. */}
        {/* ONE start/stop switch for whichever book is selected above (PAPER or LIVE).
            Stopping blocks new entries; open positions and their stops stay managed.
            It is only natively disabled while the kill switch is running. When the LIVE
            gate blocks enabling, it stays focusable and opens the confirmation dialog,
            which states the reason and shows the /api/live/gate checks plus the PAPER
            evidence — the operator must be able to read why LIVE is unavailable. */}
        <button
          type="button"
          className={`btn ${viewingLive ? (liveOn ? 'btn-danger' : '') : paperOn ? '' : 'btn-ok'}`}
          role="switch"
          aria-checked={selectedOn}
          aria-label={
            selectedOn
              ? `Stop ${activeBook} trading`
              : viewingLive && !liveAllowed
                ? `Start LIVE trading — currently blocked: ${liveBlockReason ?? 'not permitted'}`
                : `Start ${activeBook} trading`
          }
          disabled={killActive || !selectedKnown}
          title={
            !selectedKnown
              ? `Loading ${activeBook} state…`
              : killActive
              ? `${activeBook} toggle is locked while the kill switch is running`
              : viewingLive
                ? (liveDisabledReason ?? (liveOn ? 'Stop LIVE trading' : 'Start LIVE trading'))
                : paperOn
                  ? 'Stop PAPER trading: no new entries, open positions stay managed'
                  : 'Start PAPER trading'
          }
          onClick={() => onRequestToggleBook(activeBook, !selectedOn)}
          data-testid="toggle-book"
          data-live-allowed={liveAllowed ? 'true' : 'false'}
        >
          {!selectedKnown ? `… ${activeBook}` : selectedOn ? `■ Stop ${activeBook}` : `▶ Start ${activeBook}`}
        </button>
        {liveOn ? <Tag kind="live">LIVE</Tag> : <Tag kind="paper">PAPER</Tag>}
      </div>

      <div className="w-px h-5 bg-line shrink-0" aria-hidden="true" />

      {/* Feed connection dots */}
      <div
        className="flex items-center gap-2 shrink-0 max-[480px]:gap-1.5 max-[480px]:order-last max-[480px]:w-full"
        data-testid="feed-dots"
        aria-label="Feed connection state"
      >
        {FEEDS.map((name) => (
          <StatusDot
            key={name}
            ok={status?.feeds?.[name]?.connected ?? false}
            stale={status?.feeds?.[name]?.stale ?? false}
            label={name}
            title={
              status
                ? `${name}: ${status.feeds?.[name]?.connected ? 'connected' : 'offline'} · latency ${status.feeds?.[name]?.latency_ms}ms · age ${formatAge(status.feeds?.[name]?.age_seconds)}`
                : `${name}: no status yet`
            }
          />
        ))}
        <span
          className="label-b"
          title="Dashboard live socket (WS /ws/live)"
          data-testid="socket-status"
        >
          ws:{socketStatus}
        </span>
      </div>

      {/* Latency + clock */}
      <div className="flex items-center gap-2 shrink-0 max-[480px]:hidden">
        <span
          className="label-b"
          data-testid="latency"
          title={staleFeeds > 0 ? `${staleFeeds} feed(s) stale` : 'all feeds fresh'}
        >
          lat {maxLatency === null ? 'n/a' : `${maxLatency}ms`}
          {staleFeeds > 0 ? ` · ${staleFeeds} stale` : ''}
        </span>
        <span className="num text-micro text-ink2" data-testid="clock" title={`Display timezone: ${getDisplayTz()}`}>
          {formatClock(now)} <span className="label-b">{tzAbbrev()}</span>
        </span>
      </div>

      <div className="flex-1 min-w-0" />

      {/* Equity · day PnL · drawdown */}
      <div className="flex items-center gap-3 shrink-0 max-[480px]:gap-2 max-[480px]:order-last max-[480px]:w-full max-[480px]:justify-between" data-testid="topbar-metrics">
        <div className="flex flex-col items-end leading-none">
          <span className="label">{activeBook} equity</span>
          <span className="num text-[12px]" data-testid="topbar-equity">
            {book ? formatFixed(book.equity, { dp: 2 }) : 'n/a'}
          </span>
        </div>
        <div className="flex flex-col items-end leading-none">
          <span className="label">day pnl</span>
          <span
            className={`num text-[12px] ${signedClassNumber(book ? Number(book.day_pnl) : null)}`}
            data-testid="topbar-day-pnl"
          >
            {book ? formatFixed(book.day_pnl, { dp: 2, signed: true }) : 'n/a'}
          </span>
        </div>
        <div className="flex flex-col items-end leading-none">
          <span className="label">drawdown</span>
          <span className="num text-[12px]" data-testid="topbar-drawdown">
            {book ? formatPct(-Math.abs(book.drawdown_pct), 2, false) : 'n/a'}
          </span>
        </div>
      </div>

      <div className="w-px h-5 bg-line shrink-0" aria-hidden="true" />

      {/* Actions */}
      <div className="flex items-center gap-1 shrink-0">
        {criticalAlerts > 0 ? (
          <button
            type="button"
            className="btn"
            style={{ borderColor: 'var(--nd-warning)', color: 'var(--nd-warning)' }}
            onClick={onOpenSettings}
            data-testid="alert-badge"
            aria-label={`${criticalAlerts} unacknowledged critical alerts`}
          >
            ⚠ {criticalAlerts}
          </button>
        ) : null}
        <button
          type="button"
          className="btn"
          onClick={onToggleTheme}
          aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}
          data-testid="theme-toggle"
        >
          {theme === 'dark' ? '◐' : '◑'}
        </button>
        <button type="button" className="btn" onClick={onLogout} data-testid="logout">
          Sign out
        </button>
        <button
          type="button"
          className="btn btn-danger"
          onClick={onKillSwitch}
          disabled={killSwitchBusy}
          aria-label="Kill switch: flatten all positions immediately"
          data-testid="kill-switch"
          title="Independent kill switch: close everything, cancel all orders, verify flat"
        >
          {killActive ? `KILL ${killState}` : 'KILL SWITCH'}
        </button>
      </div>
    </header>
  );
}