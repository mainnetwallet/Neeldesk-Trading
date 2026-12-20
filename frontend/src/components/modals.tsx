import { useEffect, useRef, useState } from 'react';
import type { LiveGateResponse, PaperEvidence } from '../types';
import { SAMPLE_SIZE_FLOOR, formatFixed, formatInt, formatR, formatRatio } from '../lib/decimal';
import { Modal } from './Modal';
import { Tag } from './primitives';

/* ------------------------------------------------------------------ */
/* Login                                                               */
/* ------------------------------------------------------------------ */

export interface LoginModalProps {
  open: boolean;
  onSubmit: (username: string, password: string) => Promise<void>;
  error: string | null;
  busy: boolean;
  /** Rate-limit notice from the backend (`429`). */
  rateLimited?: boolean;
}

export function LoginModal({ open, onSubmit, error, busy, rateLimited }: LoginModalProps) {
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) {
      setPassword('');
    }
  }, [open]);

  return (
    <Modal
      open={open}
      title="NEELDESK sign in"
      onClose={() => undefined}
      dismissable={false}
      testId="login-modal"
      initialFocusRef={inputRef}
      footer={
        <button
          type="submit"
          form="login-form"
          className="btn btn-ok"
          disabled={busy || password.length === 0}
          data-testid="login-submit"
        >
          {busy ? 'Signing in…' : 'Sign in'}
        </button>
      }
    >
      <form
        id="login-form"
        onSubmit={async (e) => {
          e.preventDefault();
          await onSubmit(username, password);
        }}
        className="flex flex-col gap-2"
      >
        <p className="text-[11px] text-ink2 m-0">
          The dashboard uses a signed HttpOnly session cookie. Nothing is stored in the browser.
        </p>
        <label className="flex flex-col gap-1">
          <span className="label">username</span>
          <input
            name="username"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            data-testid="login-username"
          />
        </label>
        <label className="flex flex-col gap-1">
          <span className="label">password</span>
          <input
            ref={inputRef}
            name="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            data-testid="login-password"
          />
        </label>
        {rateLimited ? (
          <p className="text-[11px] m-0" style={{ color: 'var(--nd-warning)' }} role="alert">
            Too many attempts. Login is rate limited (default 10/min).
          </p>
        ) : null}
        {error ? (
          <p className="text-[11px] m-0" style={{ color: 'var(--nd-short)' }} role="alert" data-testid="login-error">
            {error}
          </p>
        ) : null}
      </form>
    </Modal>
  );
}

/* ------------------------------------------------------------------ */
/* Re-auth                                                             */
/* ------------------------------------------------------------------ */

export function ReauthModal({
  open,
  onClose,
  onSubmit,
  busy,
  error,
  reason,
}: {
  open: boolean;
  onClose: () => void;
  onSubmit: (password: string) => Promise<void>;
  busy: boolean;
  error: string | null;
  reason: string;
}) {
  const [password, setPassword] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!open) setPassword('');
  }, [open]);

  return (
    <Modal
      open={open}
      title="Re-authentication required"
      onClose={onClose}
      initialFocusRef={inputRef}
      testId="reauth-modal"
      footer={
        <>
          <button type="button" className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            type="submit"
            form="reauth-form"
            className="btn btn-ok"
            disabled={busy || password.length === 0}
            data-testid="reauth-submit"
          >
            {busy ? 'Verifying…' : 'Verify'}
          </button>
        </>
      }
    >
      <form
        id="reauth-form"
        onSubmit={async (e) => {
          e.preventDefault();
          await onSubmit(password);
        }}
        className="flex flex-col gap-2"
      >
        <p className="text-[11px] text-ink2 m-0">{reason}</p>
        <label className="flex flex-col gap-1">
          <span className="label">password</span>
          <input
            ref={inputRef}
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            data-testid="reauth-password"
          />
        </label>
        {error ? (
          <p className="text-[11px] m-0" style={{ color: 'var(--nd-short)' }} role="alert">
            {error}
          </p>
        ) : null}
      </form>
    </Modal>
  );
}

/* ------------------------------------------------------------------ */
/* LIVE enable confirmation                                            */
/* ------------------------------------------------------------------ */

export interface LiveConfirmModalProps {
  open: boolean;
  onClose: () => void;
  onConfirm: (password: string) => Promise<void>;
  gate: LiveGateResponse | null;
  gateError: string | null;
  loading: boolean;
  busy: boolean;
  error: string | null;
}

/**
 * LIVE enable confirmation.
 *
 * Plainly states that the agent sizes every trade with NO loss limit, so the whole
 * account balance is at risk; shows the PAPER evidence so far (reading `n/a` below 30
 * closed trades); requires the password again; and lists the `/api/live/gate` checks.
 */
export function LiveConfirmModal({
  open,
  onClose,
  onConfirm,
  gate,
  gateError,
  loading,
  busy,
  error,
}: LiveConfirmModalProps) {
  const [password, setPassword] = useState('');
  const [ack, setAck] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const evidence: PaperEvidence | null = gate?.paper_evidence ?? null;

  useEffect(() => {
    if (!open) {
      setPassword('');
      setAck(false);
    }
  }, [open]);

  const allChecksPass = gate ? gate.checks.every((c) => c.ok) : false;
  const canConfirm = ack && password.length > 0 && !busy && !loading && allChecksPass;

  return (
    <Modal
      open={open}
      title="Enable LIVE trading"
      onClose={onClose}
      wide
      testId="live-confirm-modal"
      initialFocusRef={inputRef}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button
            type="button"
            className="btn btn-danger"
            disabled={!canConfirm}
            onClick={() => onConfirm(password)}
            data-testid="live-confirm-submit"
            title={!allChecksPass ? 'Every gate check must pass before LIVE can be enabled' : undefined}
          >
            {busy ? 'Enabling…' : 'Enable LIVE with real funds'}
          </button>
        </>
      }
    >
      <div className="flex flex-col gap-3">
        <div
          className="p-2 border"
          style={{ borderColor: 'var(--nd-live)', background: 'color-mix(in srgb, var(--nd-live) 10%, transparent)' }}
          role="alert"
        >
          <p className="m-0 text-[12px] font-semibold" style={{ color: 'var(--nd-live)' }}>
            NO LOSS LIMIT — THE WHOLE ACCOUNT BALANCE IS AT RISK.
          </p>
          <p className="m-0 mt-1 text-[11px] text-ink2">
            The agent decides size, leverage and stops for every trade, and code never clamps or resizes those
            decisions. There is no per-trade risk cap, no daily loss limit and no automatic stop-out. Orders placed
            on the LIVE book are real Binance USDⓈ-M futures orders. A stop-loss is only as good as the liquidity at
            the moment it triggers — a gap can fill far beyond it.
          </p>
        </div>

        {/* Gate checks from GET /api/live/gate */}
        <section>
          <h3 className="label m-0 mb-1">Gate checks · /api/live/gate</h3>
          {loading ? (
            <p className="text-[11px] text-ink2 m-0" role="status">
              Loading gate checks…
            </p>
          ) : gateError ? (
            <p className="text-[11px] m-0" style={{ color: 'var(--nd-short)' }} role="alert">
              {gateError}
            </p>
          ) : gate ? (
            <table className="dtable" data-testid="gate-checks">
              <thead>
                <tr>
                  <th>check</th>
                  <th>state</th>
                  <th>detail</th>
                </tr>
              </thead>
              <tbody>
                {gate.checks.map((c) => (
                  <tr key={c.id} data-testid={`gate-${c.id}`}>
                    <td className="num text-[11px]">{c.id}</td>
                    <td>
                      <Tag kind={c.ok ? 'long' : 'short'}>{c.ok ? 'PASS' : 'BLOCK'}</Tag>
                    </td>
                    <td className="text-ink2" style={{ whiteSpace: 'normal' }}>
                      {c.detail}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : null}
        </section>

        {/* PAPER evidence */}
        <section>
          <h3 className="label m-0 mb-1">PAPER evidence so far</h3>
          {evidence ? (
            <>
              <table className="dtable" data-testid="paper-evidence">
                <tbody>
                  <tr>
                    <td className="label">closed trades</td>
                    <td className="num text-[11px]" data-testid="evidence-closed-trades">
                      {formatInt(evidence.closed_trades)}{' '}
                      <span className="label-b text-ink3">
                        ({evidence.sample_size_ok ? 'sample size met' : `below ${SAMPLE_SIZE_FLOOR} — statistics read n/a`})
                      </span>
                    </td>
                  </tr>
                  <tr>
                    <td className="label">expectancy</td>
                    <td className="num text-[11px]" data-testid="evidence-expectancy">
                      {formatR(evidence.expectancy_r)}
                    </td>
                  </tr>
                  <tr>
                    <td className="label">win rate</td>
                    <td className="num text-[11px]" data-testid="evidence-win-rate">
                      {formatRatio(evidence.win_rate === null ? null : evidence.win_rate * 100, 1) === 'n/a'
                        ? 'n/a'
                        : `${formatRatio((evidence.win_rate as number) * 100, 1)}%`}
                    </td>
                  </tr>
                  <tr>
                    <td className="label">profit factor</td>
                    <td className="num text-[11px]" data-testid="evidence-profit-factor">
                      {formatRatio(evidence.profit_factor)}
                    </td>
                  </tr>
                  <tr>
                    <td className="label">net PnL</td>
                    <td className="num text-[11px]">{formatFixed(evidence.net_pnl, { dp: 2, signed: true })} USDT</td>
                  </tr>
                  <tr>
                    <td className="label">since</td>
                    <td className="num text-[11px]">{evidence.since}</td>
                  </tr>
                </tbody>
              </table>
              {!evidence.sample_size_ok ? (
                <p className="text-[11px] m-0 mt-1" style={{ color: 'var(--nd-warning)' }}>
                  Only {formatInt(evidence.closed_trades)} of {SAMPLE_SIZE_FLOOR} required closed trades. Expectancy,
                  win rate and profit factor read <span className="num">n/a</span> and cannot support a LIVE decision.
                </p>
              ) : null}
            </>
          ) : (
            <p className="text-[11px] text-ink2 m-0">No PAPER evidence returned by the gate endpoint.</p>
          )}
        </section>

        {/* Re-auth + acknowledgement */}
        <section className="flex flex-col gap-2">
          <label className="flex flex-col gap-1">
            <span className="label">re-enter your password to authorise LIVE</span>
            <input
              ref={inputRef}
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              data-testid="live-confirm-password"
            />
          </label>
          <label className="flex items-start gap-2 text-[11px]">
            <input
              type="checkbox"
              checked={ack}
              onChange={(e) => setAck(e.target.checked)}
              style={{ width: 13, height: 13, marginTop: 1 }}
              data-testid="live-confirm-ack"
              aria-label="I understand there is no loss limit and the whole balance is at risk"
            />
            <span>
              I understand that the agent sizes every trade with <strong>no loss limit</strong>, so the whole account
              balance is at risk.
            </span>
          </label>
          {!allChecksPass && gate && !loading ? (
            <p className="text-[11px] m-0" style={{ color: 'var(--nd-warning)' }} data-testid="live-gate-blocked">
              LIVE cannot be enabled: {gate.checks.filter((c) => !c.ok).map((c) => c.id).join(', ')}.
            </p>
          ) : null}
          {error ? (
            <p className="text-[11px] m-0" style={{ color: 'var(--nd-short)' }} role="alert" data-testid="live-confirm-error">
              {error}
            </p>
          ) : null}
        </section>
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ */
/* Kill switch confirmation                                            */
/* ------------------------------------------------------------------ */

export function KillSwitchModal({
  open,
  onClose,
  onConfirm,
  scope,
  onScopeChange,
  busy,
  error,
  state,
  openPositions,
  openOrders,
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: () => Promise<void>;
  scope: 'ALL' | 'LIVE';
  onScopeChange: (scope: 'ALL' | 'LIVE') => void;
  busy: boolean;
  error: string | null;
  state: string | null;
  openPositions: number;
  openOrders: number;
}) {
  const [ack, setAck] = useState(false);
  useEffect(() => {
    if (!open) setAck(false);
  }, [open]);

  return (
    <Modal
      open={open}
      title="Kill switch"
      onClose={onClose}
      testId="kill-switch-modal"
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button
            type="button"
            className="btn btn-danger"
            disabled={busy || !ack}
            onClick={() => onConfirm()}
            data-testid="kill-confirm-submit"
          >
            {busy ? 'Executing…' : 'Execute kill switch'}
          </button>
        </>
      }
    >
      <div className="flex flex-col gap-2">
        <p className="m-0 text-[12px]" style={{ color: 'var(--nd-live)' }}>
          This cancels every open order, flattens every position it is allowed to touch and then verifies flat.
        </p>
        <p className="m-0 text-[11px] text-ink2">
          Foreign manual positions and orders are never touched. If the account cannot be verified flat the kill
          switch reports <span className="num">FAILED_PROTECTED</span> or <span className="num">FAILED_UNPROTECTED</span>{' '}
          and raises a critical alert.
        </p>
        <div className="flex items-center gap-3">
          <span className="label">scope</span>
          <label className="flex items-center gap-1 text-[11px]">
            <input
              type="radio"
              name="kill-scope"
              checked={scope === 'ALL'}
              onChange={() => onScopeChange('ALL')}
              data-testid="kill-scope-all"
            />
            <span>ALL books</span>
          </label>
          <label className="flex items-center gap-1 text-[11px]">
            <input
              type="radio"
              name="kill-scope"
              checked={scope === 'LIVE'}
              onChange={() => onScopeChange('LIVE')}
              data-testid="kill-scope-live"
            />
            <span>LIVE only</span>
          </label>
        </div>
        <table className="dtable">
          <tbody>
            <tr>
              <td className="label">open positions</td>
              <td className="num text-[11px]">{formatInt(openPositions)}</td>
            </tr>
            <tr>
              <td className="label">open orders</td>
              <td className="num text-[11px]">{formatInt(openOrders)}</td>
            </tr>
            <tr>
              <td className="label">current state</td>
              <td className="num text-[11px]">{state ?? 'n/a'}</td>
            </tr>
          </tbody>
        </table>
        <label className="flex items-start gap-2 text-[11px]">
          <input
            type="checkbox"
            checked={ack}
            onChange={(e) => setAck(e.target.checked)}
            style={{ width: 13, height: 13, marginTop: 1 }}
            data-testid="kill-confirm-ack"
            aria-label="I understand the kill switch will close all positions in scope"
          />
          <span>I understand this closes positions immediately at market and may realise losses.</span>
        </label>
        {error ? (
          <p className="text-[11px] m-0" style={{ color: 'var(--nd-short)' }} role="alert" data-testid="kill-error">
            {error}
          </p>
        ) : null}
      </div>
    </Modal>
  );
}