import { describe, expect, it } from 'vitest';
import { normalizePerformance } from '../../src/api/client';

describe('normalizePerformance', () => {
  it('flattens a per-book dict into a tagged array', () => {
    const out = normalizePerformance({
      series: { equity: { PAPER: [{ ts: 't1', value: '1' }] }, drawdown: {} },
    } as never);
    expect(out.series.equity).toEqual([{ book: 'PAPER', ts: 't1', value: '1' }]);
    expect(out.series.drawdown).toEqual([]);
  });

  it('keeps arrays and fills missing fields', () => {
    const out = normalizePerformance({ series: { equity: [{ ts: 't', book: 'PAPER', value: '2' }] } } as never);
    expect(out.series.equity).toHaveLength(1);
    expect(out.books).toEqual([]);
    expect(out.versus_shadow.verdict).toBe('insufficient data');
    expect(normalizePerformance(null).series.equity).toEqual([]);
  });
});
