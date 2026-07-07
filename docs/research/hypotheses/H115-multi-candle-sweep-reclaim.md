# H115 — Multi-candle sweep reclaim

- Status: rejected
- Algorithm: `multi_candle_sweep_reclaim_reversal`
- Date rejected: 2026-07-03

## Result

The pooled panel scan (8 instruments, ~730 days, 3,600 reclaim events, ~508
effective trading days, ATR-normalized outcomes, day-clustered errors) found no
reversal edge at any horizon. Every row leaned *negative* (continuation):
mean −0.09 to −0.22 ATR, worst t = −2.52 at 30m, hit rates 46.7–50.1%. The
single-candle H001 population scanned in the same run behaved identically
(−0.06 to −0.14 ATR, t between −0.40 and −1.83). This is the well-powered test
the original per-instrument rejections lacked: the sweep→reversal premise is
dead in both event populations, and the residual continuation lean (~0.1–0.3
pips at M1-ATR scale) is far below spread.

## Hypothesis

The strategy's sweep definition requires a single M1 candle to wick beyond a
session level and close back inside. Real stop-runs often take several minutes:
a breach candle closes beyond the level, price digests, then a later candle
reclaims it. That slower reclaim population is invisible to the current
detector and may carry the reversal edge the single-candle events lacked.

## Economic rationale

A slow reclaim shows absorbed breakout flow: the market accepted price beyond
the level, found no follow-through, and forced the breakout traders to unwind —
a stronger trapped-flow signal than a one-minute wick.

## Initial test

The edge algorithm marks a breach when a candle closes beyond a session level
(plus buffer) and emits a reversal event when a later candle closes back inside
within the `fvg_window` deadline. Single-candle wick-and-reclaim sweeps are
excluded (they are the archived H001 population), and each level resolves at
most once per day.

## Gate

Standard research gate: clustered standard errors, family FDR control in scans,
cost sanity checks, and the confirmatory rerun before any strategy work.
