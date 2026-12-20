/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  darkMode: ['class', '[data-theme="dark"]'],
  theme: {
    extend: {
      colors: {
        bg: 'var(--nd-bg)',
        panel: 'var(--nd-panel)',
        raise: 'var(--nd-panel-raised)',
        line: 'var(--nd-border)',
        lineSoft: 'var(--nd-border-soft)',
        ink: 'var(--nd-text)',
        ink2: 'var(--nd-text-secondary)',
        ink3: 'var(--nd-text-muted)',
        accent: 'var(--nd-accent)',
        accentSoft: 'var(--nd-accent-soft)',
        long: 'var(--nd-long)',
        short: 'var(--nd-short)',
        warn: 'var(--nd-warning)',
        paper: 'var(--nd-paper)',
        live: 'var(--nd-live)',
      },
      fontFamily: {
        sans: ['ui-sans-serif', 'system-ui', 'Segoe UI', 'Roboto', 'sans-serif'],
        mono: ['ui-monospace', 'Cascadia Mono', 'SF Mono', 'Menlo', 'Consolas', 'monospace'],
      },
      fontSize: {
        // The design floor is 11px: there is intentionally no smaller step.
        label: ['10.5px', { lineHeight: '13px', letterSpacing: '0.06em' }],
        micro: ['11px', { lineHeight: '14px' }],
        dense: ['12px', { lineHeight: '15px' }],
        base2: ['13px', { lineHeight: '16px' }],
        num: ['14px', { lineHeight: '17px' }],
        big: ['22px', { lineHeight: '26px' }],
        hero: ['34px', { lineHeight: '38px' }],
      },
      spacing: {
        px1: '1px',
      },
      borderRadius: {
        none: '0px',
        sm2: '2px',
        DEFAULT: '3px',
      },
      keyframes: {
        // Deliberately minimal: no profit celebration animations exist.
        ndblink: { '0%': { opacity: '1' }, '50%': { opacity: '0.35' }, '100%': { opacity: '1' } },
      },
      animation: {
        // Used ONLY for the LIVE tag / kill-switch state, never for PnL figures.
        ndblink: 'ndblink 2s steps(2, start) infinite',
      },
    },
  },
  plugins: [],
};
