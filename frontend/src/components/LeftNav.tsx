import type { RouteName } from '../lib/router';
import { href, NAV_ITEMS } from '../lib/router';

export interface LeftNavProps {
  active: RouteName;
  /** Unacknowledged CRITICAL alert count, shown next to Settings. */
  criticalAlerts: number;
  /** Live execution mode badge. */
  executionMode: string | null;
  killState: string | null;
}

const GLYPH: Record<string, string> = {
  desk: '▤',
  scanner: '⌕',
  meetings: '⚖',
  agents: '◉',
  journal: '✎',
  performance: '◔',
  playbook: '☰',
  backtest: '⏱',
  settings: '⚙',
};

/** Compact icon+label rail. Collapses to glyphs below 1400px. */
export function LeftNav({ active, criticalAlerts, executionMode, killState }: LeftNavProps) {
  const killActive = killState !== null && killState !== 'IDLE';
  return (
    <nav
      className="shrink-0 border-r border-line bg-panel flex flex-col min-h-0 w-[132px] max-[1400px]:w-[40px] max-[480px]:w-full max-[480px]:flex-row max-[480px]:border-r-0 max-[480px]:border-b max-[480px]:min-h-0"
      aria-label="Primary navigation"
      data-testid="leftnav"
    >
      {/* `min-w-0` is required for `overflow-x-auto` to clip: without it the flex row sizes
          to its content and widens the whole document beyond the 390px viewport. */}
      <ul className="list-none m-0 p-0 flex-1 min-w-0 overflow-y-auto max-[480px]:flex max-[480px]:flex-row max-[480px]:overflow-x-auto max-[480px]:flex-none max-[480px]:w-full">
        {NAV_ITEMS.map((item) => {
          const isActive = item.name === active;
          return (
            <li key={item.name}>
              <a
                href={href(item.name)}
                className={`flex items-center gap-2 px-2 py-[5px] no-underline border-l-2 max-[480px]:flex-col max-[480px]:gap-0 max-[480px]:px-2.5 max-[480px]:py-1 max-[480px]:border-l-0 max-[480px]:border-b-2 max-[480px]:shrink-0 ${
                  isActive
                    ? 'border-l-accent bg-[var(--nd-selected)] text-ink max-[480px]:border-b-accent max-[480px]:border-l-transparent'
                    : 'border-l-transparent text-ink2 hover:bg-[var(--nd-hover)] hover:text-ink'
                }`}
                aria-current={isActive ? 'page' : undefined}
                title={`${item.label} — ${item.hint}`}
                data-testid={`nav-${item.name}`}
              >
                <span aria-hidden="true" className="w-[14px] text-center text-[12px] shrink-0">
                  {GLYPH[item.name]}
                </span>
                <span className="text-[11.5px] max-[1400px]:hidden max-[480px]:inline max-[480px]:text-[9.5px] max-[480px]:leading-none truncate">{item.label}</span>
                {item.name === 'settings' && criticalAlerts > 0 ? (
                  <span
                    className="ml-auto num text-[10.5px] px-1 max-[1400px]:hidden"
                    style={{ color: 'var(--nd-warning)' }}
                    aria-label={`${criticalAlerts} unacknowledged critical alerts`}
                  >
                    {criticalAlerts}
                  </span>
                ) : null}
              </a>
            </li>
          );
        })}
      </ul>

      <div className="border-t border-line px-2 py-1.5 flex flex-col gap-1 max-[1400px]:px-1 max-[480px]:hidden">
        <span className="label max-[1400px]:hidden">mode</span>
        <span className="num text-[10.5px] text-ink2 truncate" title="Execution mode (MIRROR sizes one AI decision per book; INDEPENDENT sizes per book)">
          {executionMode ?? 'n/a'}
        </span>
        <span
          className="num text-[10.5px] truncate"
          style={{ color: killActive ? 'var(--nd-live)' : 'var(--nd-text-muted)' }}
          title="Kill switch state"
        >
          ks:{killState ?? 'n/a'}
        </span>
      </div>
    </nav>
  );
}