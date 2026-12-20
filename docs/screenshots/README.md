# Dashboard screenshots

Real captures from the running dashboard (Chromium at deviceScaleFactor 1), taken
against the deterministic mock fixture set so every value is reproducible. They
document the density contract and the states that matter.

| File | Shows |
|---|---|
| `desk-1920x1080.png` | The Desk at 1920×1080. All nine live panels at once, `scrollHeight === innerHeight === 1080`, no page scroll. Note the LIVE-on banner, the plain headline PnL with drawdown beside it, and the `n/a` statistics with their sample size. |
| `desk-mobile-390.png` | The 390 px reordered single column: chart → positions → session PnL → feeds. A different layout, not a shrunk desktop grid. |
| `desk-stale-state.png` | The stale-feed state: affected panels grey out and show the age rather than leaving an old number looking live. |
| `live-confirm-modal.png` | The LIVE confirmation dialog: the no-loss-limit warning, the gate checks, and the PAPER evidence (reading `n/a` below 30 closed trades). |

These are **fixtures, not trading results.** The numbers come from
`frontend/src/api/mockFixtures.ts`, which exists so the Playwright suite is
deterministic. No screenshot here is evidence of profit.
