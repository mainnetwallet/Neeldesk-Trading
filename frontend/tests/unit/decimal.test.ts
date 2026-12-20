import { describe, expect, it } from 'vitest';
import {
  SAMPLE_SIZE_FLOOR,
  formatDecimal,
  formatFixed,
  formatMoney,
  formatPct,
  formatPrice,
  formatQty,
  formatR,
  formatRatio,
  isZeroDecimal,
  signOf,
  signOfNumber,
  splitDecimal,
  statOrNa,
} from '../../src/lib/decimal';

/**
 * Decimal formatting edge cases.
 *
 * The core contract rule under test: money crosses the wire as a STRING and must be
 * rendered without ever going through IEEE-754, so exact strings survive verbatim and
 * very large / very small magnitudes never lose digits.
 */
describe('decimal formatting', () => {
  describe('splitDecimal', () => {
    it('splits sign, integer and fraction digits', () => {
      expect(splitDecimal('1234.5678')).toEqual({ negative: false, int: '1234', frac: '5678', invalid: false });
      expect(splitDecimal('-0.0001')).toEqual({ negative: true, int: '0', frac: '0001', invalid: false });
      expect(splitDecimal('+42')).toEqual({ negative: false, int: '42', frac: '', invalid: false });
    });

    it('expands exponent notation textually', () => {
      expect(splitDecimal('1e-7')).toEqual({ negative: false, int: '0', frac: '0000001', invalid: false });
      expect(splitDecimal('1.5e3')).toEqual({ negative: false, int: '1500', frac: '', invalid: false });
      expect(splitDecimal('2.5E-3')).toEqual({ negative: false, int: '0', frac: '0025', invalid: false });
    });

    it('treats empty and malformed input as invalid rather than zero', () => {
      expect(splitDecimal('').invalid).toBe(true);
      expect(splitDecimal('abc').invalid).toBe(true);
      expect(splitDecimal(undefined)).toEqual({ negative: false, int: '0', frac: '', invalid: false });
    });
  });

  describe('formatFixed — zero, negative, tiny, very large', () => {
    it('renders zero at the requested precision', () => {
      expect(formatFixed('0', { dp: 2 })).toBe('0.00');
      expect(formatFixed('0.0000000000', { dp: 2 })).toBe('0.00');
      expect(formatFixed('0', { dp: 4, group: false })).toBe('0.0000');
    });

    it('renders negatives with a leading minus', () => {
      expect(formatFixed('-0.5', { dp: 2 })).toBe('-0.50');
      expect(formatFixed('-1234.5', { dp: 2 })).toBe('-1,234.50');
      expect(formatFixed('-0', { dp: 2 })).toBe('0.00');
    });

    it('renders signed positives only when asked', () => {
      expect(formatFixed('0.41', { dp: 2, signed: true })).toBe('+0.41');
      expect(formatFixed('0.41', { dp: 2 })).toBe('0.41');
      expect(formatFixed('-0.41', { dp: 2, signed: true })).toBe('-0.41');
    });

    it('keeps tiny non-zero values meaningful instead of rounding them to nothing', () => {
      // formatMoney widens precision for sub-cent amounts so 0.0000001 is never "0.00".
      expect(formatMoney('0.0000001')).toBe('0.0000001');
      expect(formatMoney('0.004')).not.toBe('0.00');
      expect(formatMoney('0.41')).toBe('0.41');
    });

    it('handles very large magnitudes without precision loss', () => {
      // 1234567890123456789.99 is far beyond Number.MAX_SAFE_INTEGER; the string form must
      // survive grouping untouched.
      expect(formatFixed('1234567890123456789.99', { dp: 2 })).toBe('1,234,567,890,123,456,789.99');
      expect(formatFixed('999999999999999999999999', { dp: 0 })).toBe('999,999,999,999,999,999,999,999');
    });

    it('preserves the exact input string when no rounding is needed', () => {
      expect(formatFixed('104625.2099999999', { dp: 10 })).toBe('104,625.2099999999');
      expect(formatQty('0.01000000')).toBe('0.01');
      expect(formatQty('1.23450000', 8)).toBe('1.2345');
    });

    it('rounds half-up at the requested precision', () => {
      expect(formatFixed('1.005', { dp: 2 })).toBe('1.01');
      expect(formatFixed('1.004', { dp: 2 })).toBe('1.00');
      expect(formatFixed('9.999', { dp: 2 })).toBe('10.00');
      expect(formatFixed('-9.999', { dp: 2 })).toBe('-10.00');
      expect(formatFixed('0.99999', { dp: 4 })).toBe('1.0000');
    });

    it('carries correctly across a long run of nines', () => {
      expect(formatFixed('1.9999999999', { dp: 2 })).toBe('2.00');
      expect(formatFixed('99.999', { dp: 0 })).toBe('100');
    });

    it('returns the fallback for null/undefined/empty', () => {
      expect(formatFixed(null)).toBe('n/a');
      expect(formatFixed(undefined)).toBe('n/a');
      expect(formatFixed('')).toBe('n/a');
      expect(formatFixed(null, { fallback: '—' })).toBe('—');
    });
  });

  describe('formatMoney / formatPrice / formatQty', () => {
    it('formats money to 2dp by default', () => {
      expect(formatMoney('20.4100000000')).toBe('20.41');
      expect(formatMoney('0.1000000000')).toBe('0.10');
      expect(formatMoney('1234.5678901234')).toBe('1,234.57');
    });

    it('selects price precision by magnitude', () => {
      expect(formatPrice('104625.20')).toBe('104,625.2');
      expect(formatPrice('3884.55')).toBe('3,884.55');
      expect(formatPrice('0.38412')).toBe('0.3841');
      expect(formatPrice('104625.20', 2)).toBe('104,625.20');
    });

    it('trims meaningless trailing zeros from quantities but keeps the value', () => {
      expect(formatQty('0.010')).toBe('0.01');
      expect(formatQty('1200')).toBe('1,200');
      expect(formatQty('0.00000001')).toBe('0.00000001');
    });
  });

  describe('ratios and the sample-size gate', () => {
    it('renders null statistics as n/a', () => {
      expect(formatRatio(null)).toBe('n/a');
      expect(formatRatio(undefined)).toBe('n/a');
      expect(formatR(null)).toBe('n/a');
      expect(formatPct(null)).toBe('n/a');
    });

    it('renders present statistics', () => {
      expect(formatRatio(1.2345, 2)).toBe('1.23');
      expect(formatPct(1.23)).toBe('+1.23%');
      // `signed: false` only suppresses the explicit `+`; a negative keeps its minus.
      expect(formatPct(-2.5, 2, false)).toBe('-2.50%');
      expect(formatR(0.12)).toBe('0.12R');
    });

    it('forces n/a below the 30 closed-trade floor even if a value is present', () => {
      expect(SAMPLE_SIZE_FLOOR).toBe(30);
      expect(statOrNa(0.61, false)).toBe('n/a');
      expect(statOrNa(0.61, true)).toBe('0.61');
      expect(statOrNa(null, true)).toBe('n/a');
      expect(formatR(0.12, false)).toBe('n/a');
      expect(formatR(0.12, true)).toBe('0.12R');
    });
  });

  describe('sign helpers', () => {
    it('classifies decimal strings without floating point', () => {
      expect(signOf('0.0000000000')).toBe('flat');
      expect(signOf('-0.0000000001')).toBe('negative');
      expect(signOf('1')).toBe('positive');
      expect(signOf(null)).toBe('unknown');
      expect(signOfNumber(-0.01)).toBe('negative');
      expect(signOfNumber(0)).toBe('flat');
      expect(isZeroDecimal('-0.000')).toBe(true);
      expect(isZeroDecimal('0.001')).toBe(false);
    });
  });

  it('exposes formatDecimal as an alias of formatFixed', () => {
    expect(formatDecimal('1.005', { dp: 2 })).toBe(formatFixed('1.005', { dp: 2 }));
  });
});
