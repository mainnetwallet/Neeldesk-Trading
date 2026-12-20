/**
 * NEELDESK — application store.
 *
 * A single React context + reducer. Deliberately small: the store holds the state owned
 * by the shell (session, status, books, positions, orders, fills, execution feed, meetings,
 * logs, market strip) plus per-live-channel bookkeeping (subscriber count, last frame time,
 * stale flag) that the panels read to grey themselves out.
 *
 * Rules:
 *  • pages fetch, panels render — no component fetches its own data;
 *  • decimal strings are stored verbatim, never normalised to numbers;
 *  • every live channel records `lastFrameAt`; `markChannelStale` flips `stale` so an old
 *    payload is never presented as live.
 */

import { createContext, useContext, type ReactNode } from 'react';
import type {
  AlertItem,
  Book,
  BookState,
  ExecutionEvent,
  FillRow,
  LogEntry,
  MarketStripResponse,
  MeetingView,
  OrderRow,
  PositionsResponse,
  SessionResponse,
  StatusResponse,
} from '../types';

export type ChannelName =
  | 'status'
  | 'market'
  | 'positions'
  | 'orders'
  | 'fills'
  | 'execution'
  | 'meetings'
  | 'logs'
  | `depth:${string}`
  | `tape:${string}`
  | `chart:${string}:${string}`
  | string;

export interface ChannelState {
  /** Number of mounted subscribers. The reducer owns this so teardown is testable. */
  subscribers: number;
  /** Client receive time (ms epoch) of the newest frame, or null if none yet. */
  lastFrameAt: number | null;
  /** Set by `markChannelStale` when no frame arrived within the ceiling. */
  stale: boolean;
}

export interface StoreState {
  session: SessionResponse | null;
  sessionChecked: boolean;
  status: StatusResponse | null;
  statusError: string | null;
  strip: MarketStripResponse | null;
  positions: PositionsResponse | null;
  orders: OrderRow[];
  fills: FillRow[];
  execution: ExecutionEvent[];
  meetings: MeetingView[];
  logs: LogEntry[];
  alerts: AlertItem[];
  channels: Record<string, ChannelState>;
  /** Monotonic counter bumped whenever a live status frame lands. */
  statusSeq: number;
}

export const initialState: StoreState = {
  session: null,
  sessionChecked: false,
  status: null,
  statusError: null,
  strip: null,
  positions: null,
  orders: [],
  fills: [],
  execution: [],
  meetings: [],
  logs: [],
  alerts: [],
  channels: {},
  statusSeq: 0,
};

/* ------------------------------------------------------------------ */
/* Actions                                                             */
/* ------------------------------------------------------------------ */

export type StoreAction =
  | { type: 'session/loaded'; session: SessionResponse }
  | { type: 'session/cleared' }
  | { type: 'status/loaded'; status: StatusResponse }
  | { type: 'status/error'; error: string }
  | { type: 'strip/loaded'; strip: MarketStripResponse }
  | { type: 'positions/loaded'; positions: PositionsResponse }
  | { type: 'orders/loaded'; orders: OrderRow[] }
  | { type: 'fills/loaded'; fills: FillRow[] }
  | { type: 'execution/loaded'; events: ExecutionEvent[] }
  | { type: 'meetings/loaded'; meetings: MeetingView[] }
  | { type: 'meeting/upserted'; meeting: MeetingView }
  | { type: 'logs/loaded'; entries: LogEntry[] }
  | { type: 'alerts/loaded'; alerts: AlertItem[] }
  | { type: 'alerts/acknowledged'; id: number }
  | { type: 'book/enabled'; book: Book; enabled: boolean }
  | { type: 'live/subscribe'; channel: string }
  | { type: 'live/unsubscribe'; channel: string }
  | { type: 'live/frame'; channel: string; at: number }
  | { type: 'live/markStale'; now: number; ceilingMs?: number }
  | { type: 'live/reset' };

const DEFAULT_CHANNEL_CEILING_MS = 15_000;

function withChannel(
  channels: Record<string, ChannelState>,
  channel: string,
  patch: (prev: ChannelState) => ChannelState,
): Record<string, ChannelState> {
  const prev = channels[channel] ?? { subscribers: 0, lastFrameAt: null, stale: false };
  const next = patch(prev);
  if (next === prev) return channels;
  return { ...channels, [channel]: next };
}

export function storeReducer(state: StoreState, action: StoreAction): StoreState {
  switch (action.type) {
    case 'session/loaded':
      return { ...state, session: action.session, sessionChecked: true };

    case 'session/cleared':
      return { ...initialState, sessionChecked: true, channels: state.channels };

    case 'status/loaded': {
      return {
        ...state,
        status: action.status,
        statusError: null,
        alerts: action.status.alerts ?? state.alerts,
        statusSeq: state.statusSeq + 1,
      };
    }

    case 'status/error':
      return { ...state, statusError: action.error };

    case 'strip/loaded':
      return { ...state, strip: action.strip };

    case 'positions/loaded':
      return { ...state, positions: action.positions };

    case 'orders/loaded':
      return { ...state, orders: action.orders };

    case 'fills/loaded':
      return { ...state, fills: action.fills };

    case 'execution/loaded':
      return { ...state, execution: action.events };

    case 'meetings/loaded':
      return { ...state, meetings: action.meetings };

    case 'meeting/upserted': {
      const idx = state.meetings.findIndex((m) => m.meeting_id === action.meeting.meeting_id);
      if (idx === -1) return { ...state, meetings: [action.meeting, ...state.meetings] };
      const next = state.meetings.slice();
      next[idx] = action.meeting;
      return { ...state, meetings: next };
    }

    case 'logs/loaded':
      return { ...state, logs: action.entries };

    case 'alerts/loaded':
      return { ...state, alerts: action.alerts };

    case 'alerts/acknowledged':
      return {
        ...state,
        alerts: state.alerts.map((a) =>
          a.id === action.id ? { ...a, acknowledged_at: new Date().toISOString() } : a,
        ),
      };

    case 'book/enabled': {
      if (!state.status) return state;
      const books = state.status.books.map((b) =>
        b.book === action.book ? { ...b, enabled: action.enabled } : b,
      );
      return { ...state, status: { ...state.status, books } };
    }

    case 'live/subscribe':
      return {
        ...state,
        channels: withChannel(state.channels, action.channel, (prev) => ({
          ...prev,
          subscribers: prev.subscribers + 1,
        })),
      };

    case 'live/unsubscribe': {
      const current = state.channels[action.channel];
      // Unsubscribing a channel that was never subscribed is a no-op (keeps the reducer pure).
      if (!current) return state;
      if (current.subscribers > 1) {
        return {
          ...state,
          channels: {
            ...state.channels,
            [action.channel]: { ...current, subscribers: current.subscribers - 1 },
          },
        };
      }
      // Last subscriber gone: drop the channel entirely, so no stale flag survives unmount.
      const next = { ...state.channels };
      delete next[action.channel];
      return { ...state, channels: next };
    }

    case 'live/frame':
      return {
        ...state,
        channels: withChannel(state.channels, action.channel, (prev) => ({
          ...prev,
          lastFrameAt: action.at,
          stale: false,
        })),
        ...(action.channel === 'status' ? { statusSeq: state.statusSeq + 1 } : {}),
      };

    case 'live/markStale': {
      const ceiling = action.ceilingMs ?? DEFAULT_CHANNEL_CEILING_MS;
      let changed = false;
      const channels: Record<string, ChannelState> = { ...state.channels };
      for (const [name, ch] of Object.entries(state.channels)) {
        const age = ch.lastFrameAt === null ? Number.POSITIVE_INFINITY : action.now - ch.lastFrameAt;
        const stale = age > ceiling;
        if (stale !== ch.stale) {
          channels[name] = { ...ch, stale };
          changed = true;
        }
      }
      return changed ? { ...state, channels } : state;
    }

    case 'live/reset':
      return { ...state, channels: {} };

    default:
      return state;
  }
}

/* ------------------------------------------------------------------ */
/* Selectors                                                           */
/* ------------------------------------------------------------------ */

export function selectBook(state: StoreState, book: Book): BookState | null {
  return state.status?.books.find((b) => b.book === book) ?? null;
}

export function selectPaperBook(state: StoreState): BookState | null {
  return selectBook(state, 'PAPER');
}

export function selectLiveBook(state: StoreState): BookState | null {
  return selectBook(state, 'LIVE');
}

/** LIVE is ON only when the LIVE book exists and is enabled. */
export function isLiveOn(state: StoreState): boolean {
  return selectLiveBook(state)?.enabled === true;
}

export function selectChannel(state: StoreState, channel: string): ChannelState | undefined {
  return state.channels[channel];
}

export function isChannelStale(state: StoreState, channel: string): boolean {
  return state.channels[channel]?.stale === true;
}

export function selectUnackedCritical(state: StoreState): AlertItem[] {
  return state.alerts.filter((a) => a.level === 'CRITICAL' && !a.acknowledged_at);
}

/* ------------------------------------------------------------------ */
/* Context                                                             */
/* ------------------------------------------------------------------ */

export interface StoreContextValue {
  state: StoreState;
  dispatch: (action: StoreAction) => void;
}

export const StoreContext = createContext<StoreContextValue | null>(null);

export function StoreProvider({
  children,
  value,
}: {
  children: ReactNode;
  value: StoreContextValue;
}) {
  return <StoreContext.Provider value={value}>{children}</StoreContext.Provider>;
}

export function useStore(): StoreContextValue {
  const ctx = useContext(StoreContext);
  if (!ctx) throw new Error('useStore must be used inside <StoreProvider>');
  return ctx;
}

export function useStoreState(): StoreState {
  return useStore().state;
}

export function useDispatch(): (action: StoreAction) => void {
  return useStore().dispatch;
}