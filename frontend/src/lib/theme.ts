import { useEffect, useState } from 'react';
import type { SetupId } from '../types';

/**
 * Theme: dark by default, with a light theme. Persisted only in memory + the
 * `data-theme` attribute (no localStorage per the auth/no-storage rule — a theme is
 * a UI preference, so it is kept in `sessionStorage`, which is cleared with the tab).
 */

export type Theme = 'dark' | 'light';

const KEY = 'neeldesk.theme';

function initialTheme(): Theme {
  if (typeof document !== 'undefined') {
    const attr = document.documentElement.getAttribute('data-theme');
    if (attr === 'light' || attr === 'dark') return attr;
  }
  try {
    const stored = sessionStorage.getItem(KEY);
    if (stored === 'light' || stored === 'dark') return stored;
  } catch {
    /* private mode */
  }
  return 'dark';
}

export function useTheme(): { theme: Theme; setTheme: (t: Theme) => void; toggle: () => void } {
  const [theme, setThemeState] = useState<Theme>(initialTheme);

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    try {
      sessionStorage.setItem(KEY, theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  return {
    theme,
    setTheme: setThemeState,
    toggle: () => setThemeState((t) => (t === 'dark' ? 'light' : 'dark')),
  };
}

/* ------------------------------------------------------------------ */
/* Setup display metadata (presentation only — the contract owns ids)   */
/* ------------------------------------------------------------------ */

export interface SetupMeta {
  id: SetupId;
  name: string;
  /** `true` for S0 and AGENT, which the contract requires listed apart from S1–S4. */
  separate: boolean;
  kind: 'code' | 'agent';
}

export const SETUP_META: Record<SetupId, SetupMeta> = {
  S0: { id: 'S0', name: 'Core slow trend', separate: true, kind: 'code' },
  S1: { id: 'S1', name: 'Pullback continuation', separate: false, kind: 'code' },
  S2: { id: 'S2', name: 'Range breakout', separate: false, kind: 'code' },
  S3: { id: 'S3', name: 'Mean reversion', separate: false, kind: 'code' },
  S4: { id: 'S4', name: 'Crowding fade', separate: false, kind: 'code' },
  AGENT: { id: 'AGENT', name: 'Agent discretionary', separate: true, kind: 'agent' },
};

export const SETUP_ORDER: SetupId[] = ['S0', 'S1', 'S2', 'S3', 'S4', 'AGENT'];

export const REGIME_LABEL: Record<string, string> = {
  TREND_UP: 'Trend up',
  TREND_DOWN: 'Trend down',
  RANGE: 'Range',
  SQUEEZE: 'Squeeze',
  SHOCK: 'Shock',
};