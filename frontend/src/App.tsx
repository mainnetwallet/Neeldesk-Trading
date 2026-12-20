import { useCallback, useEffect, useMemo, useReducer, useState } from 'react';
import { api, ApiError, errorMessage, setAuthExpiredHandler } from './api/client';
import { getLiveClient, type ConnectionStatus } from './api/live';
import type {
  Book,
  ExecutionEvent,
  FillRow,
  LiveGateResponse,
  LogEntry,
  MarketStripResponse,
  MeetingView,
  OrderRow,
  PositionsResponse,
  SessionResponse,
  StatusResponse,
} from './types';
import {
  StoreProvider,
  initialState,
  isLiveOn,
  selectLiveBook,
  selectPaperBook,
  selectUnackedCritical,
  storeReducer,
} from './state/store';
import { setDisplayTz } from './lib/time';
import { useTheme } from './lib/theme';
import { useHashRoute } from './lib/router';
import { LiveBanner, TopBar } from './components/TopBar';
import { LeftNav } from './components/LeftNav';
import { KillSwitchModal, LiveConfirmModal, LoginModal, ReauthModal } from './components/modals';
import { DeskPage } from './pages/DeskPage';
import { ScannerPage } from './pages/ScannerPage';
import { MeetingsPage } from './pages/MeetingsPage';
import { AgentsPage } from './pages/AgentsPage';
import { JournalPage } from './pages/JournalPage';
import { PerformancePage } from './pages/PerformancePage';
import { PlaybookPage } from './pages/PlaybookPage';
import { BacktestPage } from './pages/BacktestPage';
import { SettingsPage } from './pages/SettingsPage';

/**
 * NEELDESK app shell.
 *
 * Owns: authentication state (in memory only — the session itself is an HttpOnly cookie),
 * the WebSocket subscriptions for the shell-wide channels, and the modal stack
 * (login, LIVE confirmation, re-auth, kill switch).
 */
export function App() {
  const [state, dispatch] = useReducer(storeReducer, initialState);
  const { route, navigate } = useHashRoute();
  const { theme, toggle: toggleTheme } = useTheme();

  const [activeBook, setActiveBook] = useState<Book>('PAPER');
  const [socketStatus, setSocketStatus] = useState<ConnectionStatus>('idle');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [loginRateLimited, setLoginRateLimited] = useState(false);
  const [loginBusy, setLoginBusy] = useState(false);

  const [toggleError, setToggleError] = useState<string | null>(null);

  const [liveModalOpen, setLiveModalOpen] = useState(false);
  const [liveGate, setLiveGate] = useState<LiveGateResponse | null>(null);
  const [liveGateError, setLiveGateError] = useState<string | null>(null);
  const [liveGateLoading, setLiveGateLoading] = useState(false);
  const [liveBusy, setLiveBusy] = useState(false);
  const [liveError, setLiveError] = useState<string | null>(null);

  const [reauthOpen, setReauthOpen] = useState(false);
  const [reauthReason, setReauthReason] = useState('This action requires a fresh re-authentication.');
  const [reauthBusy, setReauthBusy] = useState(false);
  const [reauthError, setReauthError] = useState<string | null>(null);

  const [killOpen, setKillOpen] = useState(false);
  const [killScope, setKillScope] = useState<'ALL' | 'LIVE'>('ALL');
  const [killBusy, setKillBusy] = useState(false);
  const [killError, setKillError] = useState<string | null>(null);

  const sessionChecked = state.sessionChecked;
  const authenticated = state.session?.authenticated === true;

  /* ---- auth ------------------------------------------------------ */

  const loadSession = useCallback(async () => {
    try {
      const session = await api.session();
      dispatch({ type: 'session/loaded', session });
    } catch {
      dispatch({
        type: 'session/loaded',
        session: { authenticated: false, user: null, expires_at: null, reauth_until: null } satisfies SessionResponse,
      });
    }
  }, []);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  // A 401 anywhere sends the user to login. Nothing is persisted client-side.
  useEffect(() => {
    setAuthExpiredHandler(() => {
      dispatch({
        type: 'session/loaded',
        session: { authenticated: false, user: null, expires_at: null, reauth_until: null },
      });
      navigate('login');
    });
    return () => setAuthExpiredHandler(null);
  }, [navigate]);

  const onLogin = useCallback(
    async (username: string, password: string) => {
      setLoginBusy(true);
      setLoginError(null);
      setLoginRateLimited(false);
      try {
        await api.login(username, password);
        await loadSession();
        navigate('desk');
      } catch (e) {
        if (e instanceof ApiError && e.status === 429) {
          setLoginRateLimited(true);
          setLoginError('Too many attempts. Login is rate limited.');
        } else {
          setLoginError(errorMessage(e));
        }
      } finally {
        setLoginBusy(false);
      }
    },
    [loadSession, navigate],
  );

  const onLogout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      /* the cookie may already be gone */
    }
    dispatch({ type: 'session/cleared' });
    navigate('login');
  }, [navigate]);

  /* ---- shell-wide data + live channels ---------------------------- */

  useEffect(() => {
    if (!authenticated) return;
    const ac = new AbortController();
    void (async () => {
      try {
        const status = await api.status(ac.signal);
        setDisplayTz(status.display_tz);
        dispatch({ type: 'status/loaded', status });
      } catch (e) {
        if (!ac.signal.aborted) dispatch({ type: 'status/error', error: errorMessage(e) });
      }
    })();
    return () => ac.abort();
  }, [authenticated]);

  useEffect(() => {
    if (!authenticated) return;
    const client = getLiveClient();
    client.connect();
    const offStatus = client.onStatus(setSocketStatus);

    client.subscribe('status');
    client.subscribe('market');
    client.subscribe('positions');
    client.subscribe('orders');
    client.subscribe('fills');
    client.subscribe('execution');
    client.subscribe('logs');
    client.subscribe('meetings');

    const off = client.onFrame((frame) => {
      switch (frame.type) {
        case 'status':
          setDisplayTz(frame.data.display_tz);
          dispatch({ type: 'status/loaded', status: frame.data as StatusResponse });
          break;
        case 'market':
          dispatch({ type: 'strip/loaded', strip: frame.data as MarketStripResponse });
          break;
        case 'positions':
          dispatch({ type: 'positions/loaded', positions: frame.data as PositionsResponse });
          break;
        case 'orders':
          dispatch({ type: 'orders/loaded', orders: (frame.data as { orders: OrderRow[] }).orders ?? [] });
          break;
        case 'fills':
          dispatch({ type: 'fills/loaded', fills: (frame.data as { fills: FillRow[] }).fills ?? [] });
          break;
        case 'execution':
          dispatch({ type: 'execution/loaded', events: (frame.data as { events: ExecutionEvent[] }).events ?? [] });
          break;
        case 'logs':
          dispatch({ type: 'logs/loaded', entries: (frame.data as { entries: LogEntry[] }).entries ?? [] });
          break;
        case 'meeting':
          dispatch({ type: 'meeting/upserted', meeting: frame.data as MeetingView });
          break;
        default:
          break;
      }
      dispatch({ type: 'live/frame', channel: frameChannel(frame.type), at: Date.now() });
    });

    // The engine pushes no status frames, so poll /api/status: the book switch and the header
    // would otherwise only ever show the state from the first load.
    const statusPoll = window.setInterval(() => {
      if (document.visibilityState === 'hidden') return;
      void api
        .status()
        .then((status) => dispatch({ type: 'status/loaded', status }))
        .catch(() => undefined);
    }, 5_000);

    // Watchdog: a channel with no frame inside the ceiling is marked stale, so the UI
    // greys the panel and shows the age rather than leaving an old number looking live.
    const watchdog = window.setInterval(() => {
      dispatch({ type: 'live/markStale', now: Date.now(), ceilingMs: 15_000 });
    }, 3_000);

    return () => {
      off();
      offStatus();
      window.clearInterval(statusPoll);
      window.clearInterval(watchdog);
      getLiveClient().disconnect();
    };
  }, [authenticated]);

  /* ---- book toggles ---------------------------------------------- */

  const liveBook = selectLiveBook(state);
  const paperBook = selectPaperBook(state);
  const liveOn = isLiveOn(state);
  const liveAllowed = state.status?.allow_live === true;
  const criticalAlerts = selectUnackedCritical(state).length;

  const openLiveModal = useCallback(async () => {
    setLiveModalOpen(true);
    setLiveError(null);
    setLiveGateLoading(true);
    setLiveGateError(null);
    try {
      const gate = await api.liveGate();
      setLiveGate(gate);
    } catch (e) {
      setLiveGateError(errorMessage(e));
      setLiveGate(null);
    } finally {
      setLiveGateLoading(false);
    }
  }, []);

  const onRequestToggleBook = useCallback(
    (book: Book, next: boolean) => {
      if (book === 'LIVE' && next) {
        void openLiveModal();
        return;
      }
      void (async () => {
        setToggleError(null);
        try {
          await api.toggleBook(book, next);
          dispatch({ type: 'book/enabled', book, enabled: next });
          // Re-sync from the server so the switch always shows what the engine really holds.
          try {
            dispatch({ type: 'status/loaded', status: await api.status() });
          } catch {
            /* the optimistic value stays until the next poll */
          }
        } catch (e) {
          if (e instanceof ApiError && e.isReauthRequired) {
            setReauthReason('Changing the LIVE book state requires a fresh re-authentication.');
            setReauthOpen(true);
          } else {
            setToggleError(`${next ? 'Start' : 'Stop'} ${book} failed: ${errorMessage(e)}`);
          }
        }
      })();
    },
    [openLiveModal],
  );

  const onConfirmLive = useCallback(
    async (password: string) => {
      setLiveBusy(true);
      setLiveError(null);
      try {
        await api.reauth(password);
        await api.toggleBook('LIVE', true, true);
        dispatch({ type: 'book/enabled', book: 'LIVE', enabled: true });
        const status = await api.status();
        dispatch({ type: 'status/loaded', status });
        setLiveModalOpen(false);
        setActiveBook('LIVE');
      } catch (e) {
        if (e instanceof ApiError && e.isLiveGate) {
          setLiveError(`${e.message} (${e.gateChecks.filter((c) => !c.ok).map((c) => c.id).join(', ') || 'gate'})`);
        } else {
          setLiveError(errorMessage(e));
        }
      } finally {
        setLiveBusy(false);
      }
    },
    [],
  );

  const onReauth = useCallback(
    async (password: string) => {
      setReauthBusy(true);
      setReauthError(null);
      try {
        await api.reauth(password);
        setReauthOpen(false);
        await loadSession();
      } catch (e) {
        setReauthError(errorMessage(e));
      } finally {
        setReauthBusy(false);
      }
    },
    [loadSession],
  );

  const onKillSwitch = useCallback(async () => {
    setKillBusy(true);
    setKillError(null);
    try {
      await api.killSwitch(killScope);
      const status = await api.status();
      dispatch({ type: 'status/loaded', status });
      setKillOpen(false);
    } catch (e) {
      setKillError(errorMessage(e));
    } finally {
      setKillBusy(false);
    }
  }, [killScope]);

  /* ---- store value ----------------------------------------------- */

  const storeValue = useMemo(() => ({ state, dispatch }), [state]);

  const showLogin = sessionChecked && !authenticated;
  const openOrders = state.orders.length;
  const openPositions = state.positions?.positions.length ?? 0;

  return (
    <StoreProvider value={storeValue}>
      <div className="flex flex-col h-screen max-[480px]:h-auto overflow-hidden max-[480px]:overflow-visible bg-bg">
        {/* Persistent LIVE banner: unmistakable, above everything, never dismissed. */}
        <LiveBanner book={liveBook} />

        <TopBar
          status={state.status}
          activeBook={activeBook}
          paperBook={paperBook}
          liveBook={liveBook}
          liveAllowed={liveAllowed}
          liveBlockReason={state.status?.live_block_reason ?? null}
          socketStatus={socketStatus}
          liveOn={liveOn}
          onSelectBook={setActiveBook}
          onRequestToggleBook={onRequestToggleBook}
          onKillSwitch={() => {
            setKillError(null);
            setKillOpen(true);
          }}
          killSwitchBusy={killBusy}
          theme={theme}
          onToggleTheme={toggleTheme}
          onLogout={() => void onLogout()}
          onOpenSettings={() => navigate('settings')}
          criticalAlerts={criticalAlerts}
        />

        {state.statusError && !state.status ? (
          <div
            role="alert"
            className="px-2 py-1 text-xs border-b border-line bg-panel text-ink"
            data-testid="status-error"
          >
            Status unavailable: {state.statusError} (retrying every 5s)
          </div>
        ) : null}

        {toggleError ? (
          <div
            role="alert"
            className="px-2 py-1 text-xs border-b border-line bg-panel text-ink cursor-pointer"
            data-testid="toggle-error"
            onClick={() => setToggleError(null)}
          >
            {toggleError} (tap to dismiss)
          </div>
        ) : null}

        <div className="flex flex-1 min-h-0 max-[480px]:flex-col overflow-hidden max-[480px]:overflow-visible">
          <LeftNav
            active={route.name}
            criticalAlerts={criticalAlerts}
            executionMode={state.status?.execution_mode ?? null}
            killState={state.status?.kill_switch.state ?? null}
          />
          <main
            className="flex-1 min-w-0 min-h-0 overflow-hidden max-[480px]:overflow-visible bg-bg"
            id="main-content"
            data-testid="main"
          >
            {!sessionChecked ? (
              <div className="state-block h-full" role="status">
                Checking session…
              </div>
            ) : !authenticated ? (
              <div className="state-block h-full">Sign in to view the desk.</div>
            ) : route.name === 'desk' ? (
              <DeskPage activeBook={activeBook} socketStatus={socketStatus} />
            ) : route.name === 'scanner' ? (
              <ScannerPage />
            ) : route.name === 'meetings' ? (
              <MeetingsPage meetingId={route.params[0] ?? null} onNavigate={navigate} />
            ) : route.name === 'agents' ? (
              <AgentsPage onNavigate={navigate} />
            ) : route.name === 'journal' ? (
              <JournalPage />
            ) : route.name === 'performance' ? (
              <PerformancePage />
            ) : route.name === 'playbook' ? (
              <PlaybookPage />
            ) : route.name === 'backtest' ? (
              <BacktestPage />
            ) : (
              <SettingsPage />
            )}
          </main>
        </div>

        {/* Modal stack */}
        <LoginModal
          open={showLogin}
          onSubmit={onLogin}
          error={loginError}
          busy={loginBusy}
          rateLimited={loginRateLimited}
        />
        <LiveConfirmModal
          open={liveModalOpen}
          onClose={() => setLiveModalOpen(false)}
          onConfirm={onConfirmLive}
          gate={liveGate}
          gateError={liveGateError}
          loading={liveGateLoading}
          busy={liveBusy}
          error={liveError}
        />
        <ReauthModal
          open={reauthOpen}
          onClose={() => setReauthOpen(false)}
          onSubmit={onReauth}
          busy={reauthBusy}
          error={reauthError}
          reason={reauthReason}
        />
        <KillSwitchModal
          open={killOpen}
          onClose={() => setKillOpen(false)}
          onConfirm={onKillSwitch}
          scope={killScope}
          onScopeChange={setKillScope}
          busy={killBusy}
          error={killError}
          state={state.status?.kill_switch.state ?? null}
          openPositions={openPositions}
          openOrders={openOrders}
        />
      </div>
    </StoreProvider>
  );
}

/** Map a server frame type to the reducer's channel key. */
function frameChannel(type: string): string {
  switch (type) {
    case 'execution':
      return 'execution';
    case 'meeting':
      return 'meetings';
    default:
      return type;
  }
}
