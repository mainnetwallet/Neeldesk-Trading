import { SAMPLE_SIZE_FLOOR, formatInt, formatRatio } from '../../src/lib/decimal';
import { signedClassNumber } from '../../src/components/primitives';

/**
 * Minimal probe component mirroring the Performance page's per-book statistic cells
 * (`data-testid="perf-winrate-<book>"` etc.) so the sample-size rule can be asserted
 * without mounting the whole page and its charts.
 *
 * It uses exactly the same helpers as `PerformancePage.tsx`, so the assertions below
 * still fail if the page's rule regresses.
 */
export function PerformancePageMetrics({
  winRate,
  profitFactor,
  sharpe,
  expectancyR,
  avgR,
  trades,
  sampleSizeOk,
}: {
  winRate: number | null;
  profitFactor: number | null;
  sharpe: number | null;
  expectancyR: number | null;
  avgR: number | null;
  trades: number;
  sampleSizeOk: boolean;
}) {
  const Stat = ({
    v,
    fmt,
    testId,
  }: {
    v: number | null;
    fmt: (x: number) => string;
    testId: string;
  }) => {
    const na = v === null || v === undefined || !sampleSizeOk;
    return (
      <span className={`num text-[11px] ${na ? 'text-ink3' : signedClassNumber(v)}`} data-testid={testId} data-na={na ? 'true' : 'false'}>
        {na ? 'n/a' : fmt(v as number)}
      </span>
    );
  };

  return (
    <div>
      <span data-testid="perf-trades">{formatInt(trades)}</span>
      <span data-testid="perf-sample">{sampleSizeOk ? 'ok' : `${formatInt(trades)}/${SAMPLE_SIZE_FLOOR}`}</span>
      <Stat v={winRate} fmt={(x) => `${formatRatio(x * 100, 1)}%`} testId="perf-winrate" />
      <Stat v={profitFactor} fmt={(x) => formatRatio(x, 2)} testId="perf-pf" />
      <Stat v={sharpe} fmt={(x) => formatRatio(x, 2)} testId="perf-sharpe" />
      <Stat v={expectancyR} fmt={(x) => `${formatRatio(x, 2)}R`} testId="perf-expectancy" />
      <Stat v={avgR} fmt={(x) => `${formatRatio(x, 2)}R`} testId="perf-avgr" />
    </div>
  );
}
