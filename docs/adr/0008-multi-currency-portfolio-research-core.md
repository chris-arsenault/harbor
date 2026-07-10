# 0008 - Multi-currency portfolio research core

- Status: Accepted
- Date: 2026-07-10

## Context

Harbor's original strategy pipeline evaluates one instrument at a time. That is a poor fit
for the most credible findings in the hypothesis ledger:

- H110 has useful out-of-sample information about the *size* of future daily moves, but it
  does not forecast direction.
- H113 is an economically plausible cross-sectional currency signal, but its current result
  is weak, gross of costs, and was selected after inspecting related variants.
- the intraday sweep variants have not produced robust net returns.

Treating each pair as an independent bet also duplicates exposures. For example, long
`EUR_USD` and short `USD_JPY` are both partly short USD. The current single-instrument paper
engine cannot constrain that shared currency risk or test portfolio-level turnover and costs.

## Decision

Add a pure, immutable multi-currency portfolio core alongside the existing strategy core.
It consumes only closed daily observations and caller-supplied financing/rate inputs. It has
no database, broker, clock, or UI access.

The first frozen candidate is a slow portfolio rather than another event sweep:

1. infer daily latent currency returns from a connected graph of pair returns;
2. form medium-term currency momentum and a short-horizon residual-reversal challenger;
3. admit carry only when point-in-time rate history with publication timestamps is available;
4. use an H110-motivated, independently confirmed latent-return HAR forecast as a risk scaler,
   never as directional alpha or as a claim that H110's pair-range result transfers;
5. construct one currency-neutral target, map it to tradable pairs, and divide each target
   change over five daily tranches;
6. simulate fills on the first eligible quote after a decision, with bid/ask spread,
   slippage, financing, conversion to the home currency, and portfolio constraints.

The same target generator and simulator must drive historical confirmation and shadow paper
testing. Runtime adapters may persist inputs and outputs, but may not reproduce strategy
math outside the core.

Promotion is evidence-based and one-way: `research` -> `shadow` -> `practice`. A model cannot
enter shadow paper testing until a frozen confirmatory run passes the gates in the build spec.
It cannot enter broker practice testing until at least 60 calendar days of forward shadow
evidence and the minimum sample/operational gates have been met. Live trading is outside the
scope of this decision.

## Alternatives considered

- **Promote H110 as a trading signal** - rejected because realized-range predictability says
  nothing about return direction; it belongs in sizing and risk.
- **Paper-test H113 pair by pair** - rejected because the observations and exposures are
  cross-sectionally dependent and portfolio costs cannot be recovered by summing isolated
  pair tests.
- **Run another broad parameter search over sweep variants** - rejected because repeated
  selection on the same history would increase data-mining risk without adding an economic
  source of return.
- **Make carry mandatory immediately** - rejected because Harbor does not yet have verified,
  point-in-time rate history. A zero carry weight is explicit until that external dataset is
  acquired and validated.

## Consequences

The new path is deliberately slower and produces fewer independent decisions. Results must
be reported at portfolio and currency-factor level, with turnover and all modeled costs.
Legacy single-instrument variants remain available for comparison but are not evidence for
the portfolio candidate. The repository needs immutable model specifications, research-run
manifests, decision/fill/snapshot history, and restart-safe paper state.

Two gates cannot be completed by implementation alone: obtaining trustworthy historical broker
financing vintages and accumulating forward time. They remain visible prerequisites rather than
being substituted with current rates, a rate-differential proxy, or backtest observations.
