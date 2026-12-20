import type { StrategyMatrixRow } from '../types';
import { formatFixed, formatInt, signedClassNumber, signClass, signOf } from '../lib/decimal';
import { SETUP_META, SETUP_ORDER } from '../lib/theme';
import { EmptyState, Panel, Sparkline, Tag } from './primitives';

export interface StrategyMatrixProps {
  rows: StrategyMatrixRow[];
  state: 'loading' | 'ready' | 'empty' | 'error';
  errorText?: string | null;
  onRetry?: () => void;
  stale?: boolean;
  /** Highlight the setup whose plan is selected on the Desk. */
  selectedSetup?: string | null;
  onSelectSetup?: (setup: string) => void;
}

/**
 * Panel 5 — strategy status matrix.
 *
 * Contract §4 `GET /api/strategy-matrix` requires the **AI book next to the code-only
 * shadow book** for every setup, and `separate: true` marks rows that must be listed
 * apart from S1–S4. S0 (the core slow-trend Donchian setup) and AGENT are therefore
 * rendered in their own group above the S1–S4 block.
 */
export function StrategyMatrix({
  rows,
  state,
  errorText,
  onRetry,
  stale,
  selectedSetup,
  onSelectSetup,
}: StrategyMatrixProps) {
  const byId = new Map(rows.map((r) => [r.setup, r]));
  const separate = SETUP_ORDER.filter((id) => SETUP_META[id].separate && byId.has(id)).map((id) => byId.get(id)!);
  const core = SETUP_ORDER.filter((id) => !SETUP_META[id].separate && byId.has(id)).map((id) => byId.get(id)!);
  const unknown = rows.filter((r) => !(r.setup in SETUP_META));

  const totals = rows.reduce(
    (acc, r) => {
      acc.signals += r.signals_today;
      acc.shadowOpen += r.open_shadow_positions;
      acc.aiOpen += r.open_ai_positions;
      return acc;
    },
    { signals: 0, shadowOpen: 0, aiOpen: 0 },
  );

  const renderRow = (row: StrategyMatrixRow) => {
    const meta = SETUP_META[row.setup] ?? { id: row.setup, name: 'Custom setup', separate: false, kind: 'code' as const };
    const spark = row.sparkline.map((v) => Number(v)).filter((n) => Number.isFinite(n));
    const selected = selectedSetup === row.setup;
    return (
      <tr
        key={row.setup}
        className={selected ? 'row-selected' : undefined}
        data-testid={`matrix-row-${row.setup}`}
        data-separate={row.separate ? 'true' : 'false'}
      >
        <td>
          <button
            type="button"
            className="btn px-1 py-0 border-0 bg-transparent"
            onClick={() => onSelectSetup?.(row.setup)}
            aria-pressed={selected}
            aria-label={`Select setup ${row.setup}`}
          >
            <span className="num text-[11px] text-ink">{row.setup}</span>
          </button>
        </td>
        <td className="text-ink2" title={meta.name}>
          {meta.name}
        </td>
        <td>
          <Tag
            kind={row.state === 'ACTIVE' ? 'long' : row.state === 'PAUSED' ? 'warn' : 'neutral'}
            title={`setup state ${row.state}`}
          >
            {row.state}
          </Tag>
        </td>
        <td className="text-right num text-[11px]" data-testid={`matrix-signals-${row.setup}`}>
          {formatInt(row.signals_today)}
        </td>
        {/* AI book column */}
        <td className="text-right">
          <span className={`num text-[11px] ${signedClassNumber(row.ai_net_pnl === null ? null : Number(row.ai_net_pnl))}`} data-testid={`matrix-ai-${row.setup}`}>
            {row.ai_net_pnl === null ? 'n/a' : formatFixed(row.ai_net_pnl, { dp: 2, signed: true })}
          </span>
        </td>
        {/* Code-only shadow book column */}
        <td className="text-right">
          <span className={`num text-[11px] ${signedClassNumber(row.shadow_net_pnl === null ? null : Number(row.shadow_net_pnl))}`} data-testid={`matrix-shadow-${row.setup}`}>
            {row.shadow_net_pnl === null ? 'n/a' : formatFixed(row.shadow_net_pnl, { dp: 2, signed: true })}
          </span>
        </td>
        <td>
          <div className="flex justify-end" style={{ width: 64, height: 14 }}>
            {spark.length > 0 ? (
              <Sparkline values={spark} width={64} height={14} ariaLabel={`${row.setup} cumulative net PnL`} />
            ) : (
              <span className="label-b">—</span>
            )}
          </div>
        </td>
        <td className="text-right num text-[11px] text-ink2" title="open positions (AI / shadow)">
          <span className={signClass(signOf(row.ai_net_pnl))}>{row.open_ai_positions}</span>
          <span className="text-ink3"> / </span>
          <span>{row.open_shadow_positions}</span>
        </td>
      </tr>
    );
  };

  const header = (
    <thead>
      <tr>
        <th>setup</th>
        <th>name</th>
        <th>state</th>
        <th className="text-right">sig</th>
        <th className="text-right" title="AI book cumulative net PnL">
          ai pnl
        </th>
        <th className="text-right" title="Code-only shadow book cumulative net PnL">
          shadow
        </th>
        <th className="text-right">spark</th>
        <th className="text-right" title="open positions: AI / shadow">
          open
        </th>
      </tr>
    </thead>
  );

  return (
    <Panel
      title="Strategy matrix"
      subtitle="AI book next to code-only shadow"
      state={state}
      errorText={errorText ?? undefined}
      emptyText="No setups reported"
      onRetry={onRetry}
      forceStale={stale}
      className="desk-matrix"
      testId="panel-matrix"
      bodyClassName="flex flex-col"
      aside={
        <span className="flex items-center gap-1.5">
          <span className="label-b" title="signals today (all setups)">
            sig {formatInt(totals.signals)}
          </span>
          <span className="label-b" title="open AI positions">
            ai {totals.aiOpen}
          </span>
          <span className="label-b" title="open shadow positions">
            sh {totals.shadowOpen}
          </span>
        </span>
      }
    >
      <div className="flex-1 min-h-0 overflow-y-auto panel-scroll">
        <table className="dtable">
          {header}
          <tbody>
            {/* S0 + AGENT listed apart from S1–S4, exactly as the contract marks `separate`. */}
            {separate.map(renderRow)}
            {separate.length > 0 && core.length > 0 ? (
              <tr aria-hidden="true">
                <td colSpan={8} style={{ padding: 0, borderBottom: '1px solid var(--nd-border)' }} />
              </tr>
            ) : null}
            {core.map(renderRow)}
            {unknown.map(renderRow)}
          </tbody>
        </table>
        {rows.length === 0 ? <EmptyState label="No setups reported" /> : null}
      </div>
    </Panel>
  );
}