import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, api, apiRequest, errorMessage, isApiError, setAuthExpiredHandler } from '../../src/api/client';
import { __setMockEnabled } from '../../src/api/mock';

/**
 * API client behaviour with a mocked `fetch`.
 *
 * Contract rules under test:
 *  • success unwraps the JSON body untouched (money stays a string);
 *  • non-2xx surfaces `{error, message}` as an `ApiError`;
 *  • `401` triggers the auth-expiry handler AND still throws so the caller can render
 *    its own error state;
 *  • network failures become `network_error` rather than an unhandled rejection.
 */
describe('api client', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    __setMockEnabled(false);
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockReset();
  });

  afterEach(() => {
    setAuthExpiredHandler(null);
    vi.unstubAllGlobals();
    __setMockEnabled(null);
  });

  function jsonResponse(body: unknown, status = 200): Response {
    return new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  describe('success', () => {
    it('returns the parsed body and preserves decimal strings', async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({
          env: 'demo',
          books: [
            {
              book: 'PAPER',
              enabled: true,
              equity: '20.4100000000',
              cash: '20.1',
              unrealized: '0.31',
              realized_today: '0.1',
              day_pnl: '0.41',
              drawdown_pct: 0,
              peak_equity: '20.74',
              fees_paid: '0.02',
              funding_paid: '0.001',
              margin_used: '5',
              open_positions: 1,
            },
          ],
        }),
      );

      const books = await api.books();
      expect(books.books[0].equity).toBe('20.4100000000');
      expect(typeof books.books[0].equity).toBe('string');
    });

    it('sends the request to the contract path with same-origin credentials', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ as_of: '2026-12-20T15:04:05Z', items: [] }));
      await api.marketStrip();

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe('/api/market/strip');
      expect(init.credentials).toBe('same-origin');
      expect(init.method).toBe('GET');
    });

    it('builds query strings for parameterised endpoints', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ symbol: 'BTCUSDT', timeframe: '15m', candles: [] }));
      await api.chart('BTCUSDT', '15m', 300);
      expect(fetchMock.mock.calls[0][0]).toBe('/api/chart/BTCUSDT?timeframe=15m&limit=300');
    });

    it('url-encodes path parameters', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ meeting_id: 'x' }));
      await api.meeting('mtg_2026 12/20');
      expect(fetchMock.mock.calls[0][0]).toBe('/api/meetings/mtg_2026%2012%2F20');
    });

    it('serialises a POST body as JSON', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ ok: true, book: 'LIVE', enabled: true }));
      await api.toggleBook('LIVE', true, true);
      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe('/api/books/LIVE/toggle');
      expect(init.method).toBe('POST');
      expect(init.headers['Content-Type']).toBe('application/json');
      expect(JSON.parse(init.body)).toEqual({ enabled: true, confirm: true });
    });

    it('returns undefined for a 204 response', async () => {
      fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
      await expect(apiRequest('/api/nothing')).resolves.toBeUndefined();
    });
  });

  describe('{error, message} handling', () => {
    it('throws an ApiError carrying the contract error body', async () => {
      fetchMock.mockResolvedValue(jsonResponse({ error: 'live_gate', message: 'ALLOW_LIVE is false' }, 409));

      try {
        await api.toggleBook('LIVE', true);
        throw new Error('expected a rejection');
      } catch (e) {
        expect(isApiError(e)).toBe(true);
        const err = e as ApiError;
        expect(err).toBeInstanceOf(ApiError);
        expect(err.status).toBe(409);
        expect(err.code).toBe('live_gate');
        expect(err.message).toBe('ALLOW_LIVE is false');
        expect(err.body).toEqual({ error: 'live_gate', message: 'ALLOW_LIVE is false' });
        expect(errorMessage(e)).toBe('ALLOW_LIVE is false');
      }
    });

    it('exposes gate checks attached to a 409 live_gate response', async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          {
            error: 'live_gate',
            message: 'LIVE enable blocked',
            checks: [{ id: 'allow_live', ok: false, detail: 'ALLOW_LIVE is false' }],
          },
          409,
        ),
      );
      try {
        await api.toggleBook('LIVE', true);
        throw new Error('expected a rejection');
      } catch (e) {
        const err = e as ApiError;
        expect(err.isLiveGate).toBe(true);
        expect(err.gateChecks).toHaveLength(1);
        expect(err.gateChecks[0].id).toBe('allow_live');
      }
    });

    it('flags a 403 reauth_required response', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ error: 'reauth_required', message: 're-authenticate' }, 403));
      try {
        await api.putSettings({ PAPER_START_BALANCE: '25' });
        throw new Error('expected a rejection');
      } catch (e) {
        expect((e as ApiError).isReauthRequired).toBe(true);
      }
    });

    it('falls back to a synthesised code when the body is not JSON', async () => {
      fetchMock.mockResolvedValueOnce(new Response('<html>502</html>', { status: 502 }));
      try {
        await api.status();
        throw new Error('expected a rejection');
      } catch (e) {
        const err = e as ApiError;
        expect(err.status).toBe(502);
        expect(err.code).toBe('http_502');
      }
    });

    it('reports a network failure as network_error', async () => {
      fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
      try {
        await api.status();
        throw new Error('expected a rejection');
      } catch (e) {
        const err = e as ApiError;
        expect(err.code).toBe('network_error');
        expect(err.status).toBe(0);
      }
    });
  });

  describe('401 handling', () => {
    it('invokes the auth-expired handler and still throws', async () => {
      const onExpired = vi.fn();
      setAuthExpiredHandler(onExpired);
      fetchMock.mockResolvedValueOnce(jsonResponse({ error: 'unauthenticated', message: 'no session' }, 401));

      await expect(api.status()).rejects.toThrowError(ApiError);
      expect(onExpired).toHaveBeenCalledTimes(1);
    });

    it('does not redirect for the session probe itself', async () => {
      const onExpired = vi.fn();
      setAuthExpiredHandler(onExpired);
      fetchMock.mockResolvedValueOnce(jsonResponse({ authenticated: false, user: null, expires_at: null, reauth_until: null }));

      await api.session();
      expect(onExpired).not.toHaveBeenCalled();
    });

    it('marks the error as unauthenticated for the caller to branch on', async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ error: 'unauthenticated', message: 'no session' }, 401));
      try {
        await api.positions();
        throw new Error('expected a rejection');
      } catch (e) {
        expect((e as ApiError).isUnauthenticated).toBe(true);
      }
    });
  });

  describe('abort', () => {
    it('propagates an AbortError untouched', async () => {
      const controller = new AbortController();
      fetchMock.mockImplementationOnce(() => {
        controller.abort();
        return Promise.reject(new DOMException('Aborted', 'AbortError'));
      });
      await expect(api.status(controller.signal)).rejects.toMatchObject({ name: 'AbortError' });
    });
  });
});
