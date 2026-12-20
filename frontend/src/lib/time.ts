import type { DataQuality, ISODate } from '../types';

/**
 * NEELDESK time helpers. Every user-visible timestamp is rendered in the backend's
 * `display_tz` (contract §3, `status.display_tz`), including the top-bar clock.
 */

let displayTz = 'UTC';

export function setDisplayTz(tz: string | null | undefined): void {
  if (!tz) return;
  displayTz = tz;
}

export function getDisplayTz(): string {
  return displayTz;
}

export function parseIso(input: ISODate | null | undefined): Date | null {
  if (!input) return null;
  const d = new Date(input);
  return Number.isNaN(d.getTime()) ? null : d;
}

function partsIn(d: Date, options: Intl.DateTimeFormatOptions): string {
  try {
    return new Intl.DateTimeFormat('en-GB', { ...options, timeZone: displayTz }).format(d);
  } catch {
    return new Intl.DateTimeFormat('en-GB', options).format(d);
  }
}

/** `15:04:05` in display_tz. */
export function formatClock(input: ISODate | Date | null | undefined, withSeconds = true): string {
  const d = input instanceof Date ? input : parseIso(input);
  if (!d) return '--:--:--';
  return partsIn(d, {
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' } : {}),
    hour12: false,
  });
}

/** `2026-12-20` in display_tz. */
export function formatDate(input: ISODate | Date | null | undefined): string {
  const d = input instanceof Date ? input : parseIso(input);
  if (!d) return 'n/a';
  return partsIn(d, { year: 'numeric', month: '2-digit', day: '2-digit' });
}

/** `20 Dec 15:04:05` in display_tz. */
export function formatDateTime(input: ISODate | Date | null | undefined): string {
  const d = input instanceof Date ? input : parseIso(input);
  if (!d) return 'n/a';
  return `${partsIn(d, { day: '2-digit', month: 'short' })}, ${formatClock(d)}`;
}

/** Time-of-day only, for dense tables. */
export function formatTimeShort(input: ISODate | Date | null | undefined): string {
  return formatClock(input, true);
}

export function tzAbbrev(): string {
  try {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone: displayTz,
      timeZoneName: 'short',
    }).formatToParts(new Date());
    return parts.find((p) => p.type === 'timeZoneName')?.value ?? displayTz;
  } catch {
    return displayTz;
  }
}

/* ------------------------------------------------------------------ */
/* Staleness                                                           */
/* ------------------------------------------------------------------ */

/** Age of an ISO timestamp in seconds, or `null` when unparseable. */
export function ageSeconds(input: ISODate | Date | null | undefined, now: number = Date.now()): number | null {
  const d = input instanceof Date ? input : parseIso(input);
  if (!d) return null;
  return Math.max(0, (now - d.getTime()) / 1000);
}

/**
 * A payload is stale when the server says so OR when it is older than the client-side
 * ceiling. The server remains authoritative (`quality.stale`), but a frozen socket must
 * never leave an old number looking live.
 */
export function isStale(
  quality: DataQuality | null | undefined,
  now: number = Date.now(),
  ceilingSeconds = 15,
): boolean {
  if (quality?.stale) return true;
  if (!quality) return false;
  const age = ageSeconds(quality.as_of, now);
  return age !== null && age > ceilingSeconds;
}

/** Freshness age to display, preferring the live clock over the payload's own age. */
export function qualityAge(quality: DataQuality | null | undefined, now: number = Date.now()): number {
  if (!quality) return Number.POSITIVE_INFINITY;
  const live = ageSeconds(quality.as_of, now);
  return live === null ? quality.age_seconds : live;
}

/** `0.4s` / `12s` / `3m 04s` / `2h 05m`. */
export function formatAge(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return 'n/a';
  const s = Math.max(0, seconds);
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.floor(s)}s`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const rem = Math.floor(s % 60);
    return `${m}m ${String(rem).padStart(2, '0')}s`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return `${h}h ${String(m).padStart(2, '0')}m`;
}

export function formatUptime(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return 'n/a';
  return formatAge(seconds);
}
