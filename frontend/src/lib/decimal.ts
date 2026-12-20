/**
 * NEELDESK — decimal-safe formatting.
 *
 * CONTRACT RULE (§ Conventions): every money/decimal value crosses the wire as a STRING.
 * This module therefore NEVER converts a decimal string to a JavaScript `number` for
 * display. All rounding, padding and grouping is performed on the character representation,
 * so `"1234.5678901234"` renders exactly, and a 40-digit notional never loses digits to
 * IEEE-754.
 *
 * `number` inputs are accepted only for values the contract itself defines as numbers
 * (percentages, ratios, counts) — those go through `Intl.NumberFormat` as normal.
 */

/* ------------------------------------------------------------------ */
/* Fixed-point string primitives                                       */
/* ------------------------------------------------------------------ */

export interface DecimalParts {
  negative: boolean;
  int: string;
  frac: string;
  /** true when the input was not a well-formed finite decimal. */
  invalid: boolean;
}

const DECIMAL_RE = /^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/;

/**
 * Split a decimal string into sign, integer digits and fraction digits without
 * touching floating point. Exponent notation (`1e-7`) is expanded textually.
 */
export function splitDecimal(input: string | null | undefined): DecimalParts {
  if (input === null || input === undefined) {
    return { negative: false, int: '0', frac: '', invalid: false };
  }
  const raw = String(input).trim();
  if (raw === '') return { negative: false, int: '0', frac: '', invalid: true };

  const m = DECIMAL_RE.exec(raw);
  if (!m) return { negative: false, int: '0', frac: '', invalid: true };

  const negative = m[1] === '-';
  let int = m[2] ?? '';
  let frac = m[3] ?? '';
  const exp = m[4] !== undefined ? Number.parseInt(m[4], 10) : 0;

  if (int === '' && frac === '') return { negative: false, int: '0', frac: '', invalid: true };

  if (exp !== 0) {
    if (exp > 0) {
      // Shift the decimal point right by `exp` digits.
      const digits = int + frac;
      const pointAt = int.length + exp;
      if (pointAt >= digits.length) {
        int = digits + '0'.repeat(pointAt - digits.length);
        frac = '';
      } else {
        int = digits.slice(0, pointAt);
        frac = digits.slice(pointAt);
      }
    } else {
      // Shift the decimal point left by `-exp` digits.
      const shift = -exp;
      const digits = int + frac;
      const pointAt = int.length - shift;
      if (pointAt > 0) {
        int = digits.slice(0, pointAt);
        frac = digits.slice(pointAt);
      } else {
        int = '0';
        frac = '0'.repeat(-pointAt) + digits;
      }
    }
  }

  int = int.replace(/^0+(?=\d)/, '');
  return { negative, int: int === '' ? '0' : int, frac, invalid: false };
}

/** True when the value is exactly zero (ignoring sign and trailing zeros). */
export function isZeroDecimal(input: string | null | undefined): boolean {
  const p = splitDecimal(input);
  if (p.invalid) return false;
  return /^0*$/.test(p.int) && /^0*$/.test(p.frac);
}

function roundFracHalfUp(frac: string, dp: number): { frac: string; carry: boolean } {
  if (dp <= 0) {
    // Round the integer part using the first dropped fraction digit.
    const first = frac.charAt(0);
    return { frac: '', carry: first !== '' && first >= '5' };
  }
  if (frac.length <= dp) return { frac: frac.padEnd(dp, '0'), carry: false };

  const kept = frac.slice(0, dp);
  const nextDigit = frac.charAt(dp);
  if (nextDigit < '5') return { frac: kept, carry: false };

  // Increment the kept fraction textually.
  const digits = kept.split('');
  let i = digits.length - 1;
  while (i >= 0) {
    if (digits[i] === '9') {
      digits[i] = '0';
      i -= 1;
    } else {
      digits[i] = String(Number(digits[i]) + 1);
      return { frac: digits.join(''), carry: false };
    }
  }
  return { frac: digits.join(''), carry: true };
}

function incrementInt(int: string): string {
  const digits = int.split('');
  let i = digits.length - 1;
  while (i >= 0) {
    if (digits[i] === '9') {
      digits[i] = '0';
      i -= 1;
    } else {
      digits[i] = String(Number(digits[i]) + 1);
      return digits.join('');
    }
  }
  return '1' + digits.join('');
}

/** Group integer digits with thin thousands separators. Pure string operation. */
function groupInt(int: string, separator = ','): string {
  return int.replace(/\B(?=(\d{3})+(?!\d))/g, separator);
}

export interface FixedOptions {
  /** Number of fraction digits to render (default 2). */
  dp?: number;
  /** Group thousands (default true). */
  group?: boolean;
  /** Always render the sign for positive values too (default false). */
  signed?: boolean;
  /** Render an explicit `+` instead of nothing for zero when `signed` (default false). */
  signZero?: boolean;
  /** Text returned when the value is null/undefined. */
  fallback?: string;
}

/**
 * Format a decimal string at fixed precision, entirely in string space.
 * Rounding is half-up away from zero, which matches exchange tick rendering.
 */
export function formatFixed(input: string | null | undefined, options: FixedOptions = {}): string {
  const { dp = 2, group = true, signed = false, signZero = false, fallback = 'n/a' } = options;
  if (input === null || input === undefined || String(input).trim() === '') return fallback;

  const p = splitDecimal(input);
  if (p.invalid) return fallback;

  let int = p.int;
  const { frac: keptFrac, carry } = roundFracHalfUp(p.frac, dp);
  if (carry) int = incrementInt(int);

  const zero = /^0*$/.test(int) && /^0*$/.test(keptFrac);
  const negative = p.negative && !(zero && !signZero);

  const intText = group ? groupInt(int) : int;
  const fracText = dp > 0 ? '.' + keptFrac : '';
  const sign = negative ? '-' : signed ? '+' : '';
  return `${sign}${intText}${fracText}`;
}

/** Alias used across the app for generic decimal-safe rendering. */
export const formatDecimal = formatFixed;

/* ------------------------------------------------------------------ */
/* Money / price / quantity                                            */
/* ------------------------------------------------------------------ */

/** USDT money with 2 decimals by default, keeping small values meaningful. */
export function formatMoney(input: string | null | undefined, options: FixedOptions = {}): string {
  const dp = options.dp ?? defaultMoneyDp(input);
  return formatFixed(input, { ...options, dp });
}

/**
 * Money precision policy: 2 decimals normally, but never round a non-zero amount
 * down to `0.00` — below that threshold the available significant digits are shown.
 */
function defaultMoneyDp(input: string | null | undefined): number {
  if (input === null || input === undefined) return 2;
  const p = splitDecimal(input);
  if (p.invalid) return 2;
  if (/^0*$/.test(p.int)) {
    const leadingZeros = /^0*/.exec(p.frac)?.[0].length ?? 0;
    const significant = p.frac.slice(leadingZeros);
    if (significant.length > 0 && leadingZeros + 2 > 2) {
      return Math.min(leadingZeros + Math.min(significant.length, 4), 12);
    }
  }
  return 2;
}

/** Prices keep more precision; magnitude-aware so both BTC and SHIB read well. */
export function formatPrice(input: string | null | undefined, dp?: number): string {
  if (input === null || input === undefined) return 'n/a';
  if (dp !== undefined) return formatFixed(input, { dp });
  const p = splitDecimal(input);
  if (p.invalid) return 'n/a';
  const intDigits = p.int.replace(/^0+/, '').length;
  if (intDigits >= 5) return formatFixed(input, { dp: 1 });
  if (intDigits >= 1) return formatFixed(input, { dp: 2 });
  const leadingZeros = /^0*/.exec(p.frac)?.[0].length ?? 0;
  return formatFixed(input, { dp: Math.min(leadingZeros + 4, 10) });
}

/** Quantities: keep the contract's own precision but trim meaningless trailing zeros. */
export function formatQty(input: string | null | undefined, maxDp = 8): string {
  if (input === null || input === undefined) return 'n/a';
  const p = splitDecimal(input);
  if (p.invalid) return 'n/a';
  const trimmed = p.frac.replace(/0+$/, '');
  return formatFixed(input, { dp: Math.min(trimmed.length, maxDp) });
}

/* ------------------------------------------------------------------ */
/* Percentages / ratios (contract-typed as numbers)                    */
/* ------------------------------------------------------------------ */

const nfCache = new Map<string, Intl.NumberFormat>();

function nf(dp: number, signed: boolean): Intl.NumberFormat {
  const key = `${dp}:${signed}`;
  let f = nfCache.get(key);
  if (!f) {
    f = new Intl.NumberFormat('en-US', {
      minimumFractionDigits: dp,
      maximumFractionDigits: dp,
      signDisplay: signed ? 'exceptZero' : 'auto',
    });
    nfCache.set(key, f);
  }
  return f;
}

/** `null` → `n/a` per the sample-size rule. */
export function formatRatio(value: number | null | undefined, dp = 2): string {
  if (value === null || value === undefined || Number.isNaN(value)) return 'n/a';
  if (!Number.isFinite(value)) return 'n/a';
  return nf(dp, false).format(value);
}

export function formatPct(value: number | null | undefined, dp = 2, signed = true): string {
  if (value === null || value === undefined || Number.isNaN(value)) return 'n/a';
  if (!Number.isFinite(value)) return 'n/a';
  return `${nf(dp, signed).format(value)}%`;
}

export function formatInt(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return 'n/a';
  return nf(0, false).format(value);
}

export function formatCompact(value: number | null | undefined, dp = 1): string {
  if (value === null || value === undefined || Number.isNaN(value)) return 'n/a';
  const abs = Math.abs(value);
  if (abs >= 1e12) return `${nf(dp, false).format(value / 1e12)}T`;
  if (abs >= 1e9) return `${nf(dp, false).format(value / 1e9)}B`;
  if (abs >= 1e6) return `${nf(dp, false).format(value / 1e6)}M`;
  if (abs >= 1e3) return `${nf(dp, false).format(value / 1e3)}K`;
  return nf(dp, false).format(value);
}

/** Compact money from a decimal string, still string-parsed (never float-multiplied). */
export function formatCompactMoney(input: string | null | undefined, dp = 1): string {
  if (input === null || input === undefined) return 'n/a';
  const p = splitDecimal(input);
  if (p.invalid) return 'n/a';
  const intDigits = p.int.replace(/^0+/, '').length;
  if (intDigits >= 13) return `${formatFixed(input, { dp, group: false })}T*`;
  if (intDigits >= 10) return `${formatFixed(input, { dp, group: false })}B*`;
  if (intDigits >= 7) return `${formatFixed(input, { dp, group: false })}M*`;
  return formatFixed(input, { dp: 0 });
}

/* ------------------------------------------------------------------ */
/* Sample-size gate (contract §10)                                     */
/* ------------------------------------------------------------------ */

export const SAMPLE_SIZE_FLOOR = 30;

/**
 * Contract: statistics read `null` until 30 closed trades and the UI must render `n/a`.
 * The server is authoritative (it sends `null`); this guard additionally protects against
 * a stale cached payload rendered before the sample matured.
 */
export function statOrNa(
  value: number | null | undefined,
  sampleSizeOk: boolean | undefined,
  formatter: (v: number) => string = (v) => formatRatio(v),
): string {
  if (value === null || value === undefined) return 'n/a';
  if (sampleSizeOk === false) return 'n/a';
  return formatter(value);
}

/** Expectancy is expressed in R; a null R multiple always reads `n/a`. */
export function formatR(value: number | null | undefined, sampleSizeOk?: boolean): string {
  return statOrNa(value, sampleSizeOk, (v) => `${formatRatio(v, 2)}R`);
}

/* ------------------------------------------------------------------ */
/* Signs / colours (never glow, never animate)                         */
/* ------------------------------------------------------------------ */

export type SignKind = 'positive' | 'negative' | 'flat' | 'unknown';

export function signOf(input: string | null | undefined): SignKind {
  if (input === null || input === undefined) return 'unknown';
  const p = splitDecimal(input);
  if (p.invalid) return 'unknown';
  if (isZeroDecimal(input)) return 'flat';
  return p.negative ? 'negative' : 'positive';
}

export function signOfNumber(value: number | null | undefined): SignKind {
  if (value === null || value === undefined || Number.isNaN(value)) return 'unknown';
  if (value === 0) return 'flat';
  return value < 0 ? 'negative' : 'positive';
}

/** Plain text class; no animation, no glow, no drop shadow — by design. */
export function signClass(kind: SignKind): string {
  switch (kind) {
    case 'positive':
      return 'text-long';
    case 'negative':
      return 'text-short';
    case 'flat':
      return 'text-ink2';
    default:
      return 'text-ink3';
  }
}
