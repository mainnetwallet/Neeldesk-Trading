import type { ApiErrorBody, GateCheck } from '../types';

/**
 * Every non-2xx NEELDESK response is `{error, message}` (contract §Conventions).
 * `ApiError` carries that shape plus the HTTP status so callers can branch on
 * `401` (→ login), `403 reauth_required` (→ re-auth modal) and `409 live_gate`.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: ApiErrorBody & { checks?: GateCheck[] };

  constructor(status: number, body: ApiErrorBody & { checks?: GateCheck[] }) {
    super(body.message || body.error);
    this.name = 'ApiError';
    this.status = status;
    this.code = body.error;
    this.body = body;
  }

  get isUnauthenticated(): boolean {
    return this.status === 401 || this.code === 'unauthenticated';
  }

  get isReauthRequired(): boolean {
    return this.status === 403 && this.code === 'reauth_required';
  }

  get isLiveGate(): boolean {
    return this.status === 409 && this.code === 'live_gate';
  }

  get gateChecks(): GateCheck[] {
    return this.body.checks ?? [];
  }
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof ApiError || (e instanceof Error && e.name === 'ApiError' && 'status' in e);
}

export function isAbortError(e: unknown): boolean {
  return e instanceof DOMException ? e.name === 'AbortError' : e instanceof Error && e.name === 'AbortError';
}

export function errorMessage(e: unknown): string {
  if (isApiError(e)) return e.message || e.code;
  if (e instanceof Error) return e.message;
  return String(e);
}
