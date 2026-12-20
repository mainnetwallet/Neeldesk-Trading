import { describe, expect, it } from 'vitest';
import {
  initialState,
  isChannelStale,
  isLiveOn,
  selectBook,
  selectChannel,
  selectPaperBook,
  selectUnackedCritical,
  storeReducer,
  type StoreState,
} from '../../src/state/store';
import type { StoreActionLike } from './helpers';
import type { StatusResponse } from '../../src/types';
import { makeStatus } from './helpers';

/**
 * Live store reducer.
 *
 * Covers subscribe/update/unmount reference counting and stale marking: a channel with
 * no frame inside the ceiling must flip to `stale` (so the panel greys out), and the
 * last unsubscribe must remove the channel entirely so no stale flag outlives it.
 */
describe('live store reducer', () => {
  const reduce = (state: StoreState, ...actions: StoreActionLike[]): StoreState =>
    actions.reduce((acc, action) => storeReducer(acc, action as never), state);

  describe('subscriptions', () => {
    it('increments the subscriber count per subscribe', () => {
      const s = reduce(initialState, { type: 'live/subscribe', channel: 'depth:BTCUSDT' });
      expect(selectChannel(s, 'depth:BTCUSDT')).toEqual({ subscribers: 1, lastFrameAt: null, stale: false });

      const s2 = storeReducer(s, { type: 'live/subscribe', channel: 'depth:BTCUSDT' });
      expect(selectChannel(s2, 'depth:BTCUSDT')?.subscribers).toBe(2);
    });

    it('tracks channels independently', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'depth:BTCUSDT' },
        { type: 'live/subscribe', channel: 'tape:BTCUSDT' },
        { type: 'live/subscribe', channel: 'status' },
      );
      expect(Object.keys(s.channels).sort()).toEqual(['depth:BTCUSDT', 'status', 'tape:BTCUSDT']);
    });

    it('decrements on partial unsubscribe without dropping the channel', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'tape:BTCUSDT' },
        { type: 'live/subscribe', channel: 'tape:BTCUSDT' },
        { type: 'live/unsubscribe', channel: 'tape:BTCUSDT' },
      );
      expect(selectChannel(s, 'tape:BTCUSDT')?.subscribers).toBe(1);
    });

    it('removes the channel entirely when the final subscriber unmounts', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'chart:BTCUSDT:15m' },
        { type: 'live/frame', channel: 'chart:BTCUSDT:15m', at: 1_000 },
        { type: 'live/unsubscribe', channel: 'chart:BTCUSDT:15m' },
      );
      // No stale flag may survive the unmount: the panel is gone, not stale.
      expect(s.channels['chart:BTCUSDT:15m']).toBeUndefined();
      expect(isChannelStale(s, 'chart:BTCUSDT:15m')).toBe(false);
    });

    it('ignores an unsubscribe for a channel that was never subscribed', () => {
      const s = storeReducer(initialState, { type: 'live/unsubscribe', channel: 'nope' });
      expect(s).toBe(initialState);
    });

    it('does not mutate the previous state object', () => {
      const before = reduce(initialState, { type: 'live/subscribe', channel: 'status' });
      const snapshot = JSON.stringify(before.channels);
      storeReducer(before, { type: 'live/subscribe', channel: 'status' });
      expect(JSON.stringify(before.channels)).toBe(snapshot);
    });
  });

  describe('frames and staleness', () => {
    it('records the last frame time and clears stale', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'market' },
        { type: 'live/frame', channel: 'market', at: 5_000 },
      );
      expect(selectChannel(s, 'market')).toMatchObject({ lastFrameAt: 5_000, stale: false });
    });

    it('marks a channel stale once the ceiling passes with no frame', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'market' },
        { type: 'live/frame', channel: 'market', at: 1_000 },
        { type: 'live/markStale', now: 10_000, ceilingMs: 5_000 },
      );
      expect(isChannelStale(s, 'market')).toBe(true);
    });

    it('keeps a channel fresh while frames keep arriving', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'market' },
        { type: 'live/frame', channel: 'market', at: 1_000 },
        { type: 'live/markStale', now: 4_000, ceilingMs: 5_000 },
        { type: 'live/frame', channel: 'market', at: 5_000 },
        { type: 'live/markStale', now: 9_000, ceilingMs: 5_000 },
      );
      expect(isChannelStale(s, 'market')).toBe(false);
      expect(selectChannel(s, 'market')?.lastFrameAt).toBe(5_000);
    });

    it('marks a subscribed channel with no frame at all as stale', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'fills' },
        { type: 'live/markStale', now: 20_000, ceilingMs: 5_000 },
      );
      expect(isChannelStale(s, 'fills')).toBe(true);
    });

    it('clears stale again when a fresh frame lands', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'fills' },
        { type: 'live/frame', channel: 'fills', at: 1_000 },
        { type: 'live/markStale', now: 99_000, ceilingMs: 5_000 },
        { type: 'live/frame', channel: 'fills', at: 100_000 },
      );
      expect(isChannelStale(s, 'fills')).toBe(false);
    });

    it('returns the identical state object when nothing became stale', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'market' },
        { type: 'live/frame', channel: 'market', at: 1_000 },
      );
      expect(storeReducer(s, { type: 'live/markStale', now: 2_000, ceilingMs: 5_000 })).toBe(s);
    });

    it('bumps statusSeq only for status frames', () => {
      const s = reduce(
        initialState,
        { type: 'live/frame', channel: 'market', at: 1 },
        { type: 'live/frame', channel: 'status', at: 2 },
        { type: 'live/frame', channel: 'status', at: 3 },
      );
      expect(s.statusSeq).toBe(2);
    });
  });

  describe('status, books and alerts', () => {
    it('stores the status payload and its books', () => {
      const status: StatusResponse = makeStatus();
      const s = storeReducer(initialState, { type: 'status/loaded', status });
      expect(s.status?.books).toHaveLength(2);
      expect(selectPaperBook(s)?.equity).toBe('20.4100000000');
      expect(selectBook(s, 'LIVE')?.book).toBe('LIVE');
    });

    it('reports LIVE on only when the LIVE book is enabled', () => {
      const off = storeReducer(initialState, { type: 'status/loaded', status: makeStatus({ liveEnabled: false }) });
      expect(isLiveOn(off)).toBe(false);
      const on = storeReducer(off, { type: 'status/loaded', status: makeStatus({ liveEnabled: true }) });
      expect(isLiveOn(on)).toBe(true);
    });

    it('patches a single book flag without touching the other book', () => {
      const s = reduce(
        initialState,
        { type: 'status/loaded', status: makeStatus({ liveEnabled: false }) },
        { type: 'book/enabled', book: 'LIVE', enabled: true },
      );
      expect(selectBook(s, 'LIVE')?.enabled).toBe(true);
      expect(selectBook(s, 'PAPER')?.equity).toBe('20.4100000000');
    });

    it('keeps decimal strings verbatim', () => {
      const s = storeReducer(initialState, { type: 'status/loaded', status: makeStatus() });
      expect(selectPaperBook(s)?.day_pnl).toBe('0.4100000000');
      expect(typeof selectPaperBook(s)?.day_pnl).toBe('string');
    });

    it('collects unacknowledged critical alerts only', () => {
      const s = storeReducer(initialState, {
        type: 'status/loaded',
        status: makeStatus({
          alerts: [
            { id: 1, at: '2026-12-20T15:00:00Z', level: 'CRITICAL', code: 'X', message: 'm', book: null, acknowledged_at: null },
            { id: 2, at: '2026-12-20T15:00:00Z', level: 'CRITICAL', code: 'Y', message: 'm', book: null, acknowledged_at: '2026-12-20T15:01:00Z' },
            { id: 3, at: '2026-12-20T15:00:00Z', level: 'WARNING', code: 'Z', message: 'm', book: null, acknowledged_at: null },
          ],
        }),
      });
      expect(selectUnackedCritical(s).map((a) => a.id)).toEqual([1]);
    });

    it('acknowledges an alert in place', () => {
      const s = reduce(
        initialState,
        {
          type: 'alerts/loaded',
          alerts: [{ id: 7, at: '2026-12-20T15:00:00Z', level: 'CRITICAL', code: 'X', message: 'm', book: null, acknowledged_at: null }],
        },
        { type: 'alerts/acknowledged', id: 7 },
      );
      expect(s.alerts[0].acknowledged_at).not.toBeNull();
    });
  });

  describe('session and collections', () => {
    it('stores the session and marks it checked', () => {
      const s = storeReducer(initialState, {
        type: 'session/loaded',
        session: { authenticated: true, user: 'admin', expires_at: null, reauth_until: null },
      });
      expect(s.sessionChecked).toBe(true);
      expect(s.session?.authenticated).toBe(true);
    });

    it('clears session data on logout but keeps channel bookkeeping', () => {
      const s = reduce(
        initialState,
        { type: 'live/subscribe', channel: 'status' },
        { type: 'session/loaded', session: { authenticated: true, user: 'admin', expires_at: null, reauth_until: null } },
        { type: 'session/cleared' },
      );
      expect(s.session).toBeNull();
      expect(s.sessionChecked).toBe(true);
      expect(s.channels['status']).toBeDefined();
    });

    it('upserts a meeting frame by id', () => {
      const base = { meeting_id: 'mtg_1' } as never;
      const s = reduce(
        initialState,
        { type: 'meeting/upserted', meeting: base },
        { type: 'meeting/upserted', meeting: { meeting_id: 'mtg_1', decision: 'LONG' } as never },
      );
      expect(s.meetings).toHaveLength(1);
      expect(s.meetings[0].decision).toBe('LONG');
    });

    it('prepends unseen meetings', () => {
      const s = reduce(
        initialState,
        { type: 'meeting/upserted', meeting: { meeting_id: 'a' } as never },
        { type: 'meeting/upserted', meeting: { meeting_id: 'b' } as never },
      );
      expect(s.meetings.map((m) => m.meeting_id)).toEqual(['b', 'a']);
    });

    it('ignores an unknown action', () => {
      expect(storeReducer(initialState, { type: 'nope' } as never)).toBe(initialState);
    });
  });
});
