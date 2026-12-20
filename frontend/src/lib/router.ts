import { useCallback, useEffect, useState } from 'react';

/**
 * NEELDESK routing: a tiny hash-based router.
 *
 * Chosen over react-router-dom deliberately:
 *  • the SPA is served by FastAPI behind a reverse proxy that may not rewrite deep paths;
 *    hash routes need no server fallback at all;
 *  • the whole router is ~60 lines, which keeps the density-critical bundle small.
 *
 * Routes: #/desk · #/scanner · #/meetings · #/meetings/:id · #/agents · #/journal ·
 *         #/performance · #/playbook · #/backtest · #/settings · #/login
 */

export type RouteName =
  | 'desk'
  | 'scanner'
  | 'meetings'
  | 'agents'
  | 'journal'
  | 'performance'
  | 'playbook'
  | 'backtest'
  | 'settings'
  | 'login';

export interface Route {
  name: RouteName;
  /** Path segments after the route name, e.g. `['mtg_123']` for `#/meetings/mtg_123`. */
  params: string[];
}

const NAV: RouteName[] = [
  'desk',
  'scanner',
  'meetings',
  'agents',
  'journal',
  'performance',
  'playbook',
  'backtest',
  'settings',
];

export function parseHash(hash: string): Route {
  const clean = hash.replace(/^#\/?/, '').split('?')[0];
  const segments = clean.split('/').filter(Boolean);
  const head = (segments[0] ?? '').toLowerCase();
  if (head === '' || head === 'desk') return { name: 'desk', params: segments.slice(1) };
  if (head === 'login') return { name: 'login', params: segments.slice(1) };
  if ((NAV as string[]).includes(head)) return { name: head as RouteName, params: segments.slice(1) };
  return { name: 'desk', params: [] };
}

export function href(route: RouteName, ...params: string[]): string {
  const suffix = params.filter(Boolean).join('/');
  return `#/${route}${suffix ? `/${suffix}` : ''}`;
}

export function useHashRoute(): { route: Route; navigate: (route: RouteName, ...params: string[]) => void } {
  const [route, setRoute] = useState<Route>(() =>
    parseHash(typeof window === 'undefined' ? '' : window.location.hash),
  );

  useEffect(() => {
    const onChange = () => setRoute(parseHash(window.location.hash));
    window.addEventListener('hashchange', onChange);
    return () => window.removeEventListener('hashchange', onChange);
  }, []);

  const navigate = useCallback((name: RouteName, ...params: string[]) => {
    const next = href(name, ...params);
    if (window.location.hash === next) {
      setRoute(parseHash(next));
      return;
    }
    window.location.hash = next;
  }, []);

  return { route, navigate };
}

export const NAV_ITEMS: { name: RouteName; label: string; hint: string }[] = [
  { name: 'desk', label: 'Desk', hint: 'Live desk: 9 panels, zero scroll' },
  { name: 'scanner', label: 'Scanner', hint: 'Ranked universe and setup candidates' },
  { name: 'meetings', label: 'Meetings', hint: '11-agent trade meetings, transcripts, votes' },
  { name: 'agents', label: 'Agents', hint: 'Live: which agent is doing what' },
  { name: 'journal', label: 'Journal', hint: 'Closed trades, realised PnL, reviews' },
  { name: 'performance', label: 'Performance', hint: 'AI vs code-only shadow vs buy-and-hold' },
  { name: 'playbook', label: 'Playbook', hint: 'Setups, challenger rules, agent scores' },
  { name: 'backtest', label: 'Backtest', hint: 'Walk-forward runs, windows, bootstrap CIs' },
  { name: 'settings', label: 'Settings', hint: 'Configuration, secrets, logs, alerts' },
];