# Backlog

Planned-but-not-built work. Each item is a positive assertion of future-state behavior.

## Strategy Research

- Add a high-impact news pause filter fed by a maintained calendar source.
- Add previous-day-high/low (PDH/PDL) levels alongside the Asia/London session levels, which requires tracking the prior trading day's range and extending the persisted session-levels schema.
- Add richer slippage models from recorded practice fills.
- Thread previous-day high/low through the live, paper-forward, and edge-study session-level computation (and persist PDH/PDL on the sessions table) so every path sweeps the same prior-day levels the backtester now does.
- Add an OANDA order-book and position-book snapshot recorder that captures the ~20-minute liquidity-cluster snapshots forward, building local history for a future "sweep sits on a visible cluster" entry filter and "next cluster as draw" target.
- Add live order management for trailing and partial exits so a promoted variant whose exit mode needs active broker management can run live (deferred from the exit-decoupling research work per ADR 0007).
- Add conditional (define-by-run) search-space sampling so exit-mode-specific parameters (partial_fraction, partial_at_r, atr_trail_mult, time_stop_minutes) are only drawn when their exit_mode is selected, instead of being sampled on every trial as the current flat search space does.
- Add a forex-sentiment positioning filter from OANDA Forex Labs long/short ratios as a contrarian gate.
- Acquire and validate immutable point-in-time historical broker instrument financing vintages,
  including long/short rates, weekday days-charged schedules, publication timestamps, and revision
  policy, before accepting a cost-complete H117 confirmation. Currency rates remain a separate
  prerequisite for enabling the carry challenger.
- Source enough quality-complete synchronized history for H117's frozen final-20% confirmation to
  contain at least 500 decisions; do not substitute pair rows for independent portfolio dates.

## Operations

- Add Prometheus metrics for feed health, reconnects, latency, signals, fills, and equity.
- Add a daily exported research report for backtest, optimizer, and forward-test comparisons.
- Accumulate at least 60 calendar days and 40 eligible H117 shadow decisions after historical
  confirmation; elapsed forward evidence cannot be backfilled.
- Add deployment smoke checks through the LAN endpoint at `192.168.66.3:30091`.

## Product

- Add authenticated remote mobile views tuned for fast status checks.
- Add chart replay controls for backtest and forward-test trade review.
