# H117 - Multi-currency portfolio forward test (build spec)

Status: implemented; frozen confirmation not yet run; not approved for paper promotion
Owner: Harbor research pipeline
Related findings: H110, H113
Decision: `docs/adr/0008-multi-currency-portfolio-research-core.md`

## 1. Objective

Build one reproducible, cost-aware candidate that can earn a shadow paper test. The candidate
must combine economically distinct currency-level signals, control duplicated exposures, and
use the existing H110 result only to forecast risk. It is not a request to optimize weights
until an attractive backtest appears.

The output of this phase is either:

- a frozen model version with a passing confirmatory report and a restart-safe shadow run; or
- an explicit rejection with the complete run manifest retained.

No live orders are in scope. Broker practice orders are a later gate.

## 2. Frozen universe and observation clock

Version `h117-v1` uses the connected default research graph:

`GBP_USD, EUR_USD, USD_JPY, EUR_JPY, GBP_JPY, AUD_JPY, AUD_USD, EUR_GBP`

The latent currencies are `AUD, EUR, GBP, JPY, USD`; USD is the reporting/home currency. Every
decision uses observations whose daily candle has closed. The executable OANDA FX session is
17:05 through 16:59 `America/New_York`: the final 16:58 M1 candle closes the decision panel at
16:59, and execution waits through the daily break for a fresh quote after 17:05. Timezone
conversion includes daylight-saving transitions. Missing or partial days are ineligible rather
than forward-filled. This follows OANDA's published
[FX hours](https://www.oanda.com/us-en/trading/hours-of-operation/).

All pair prices are oriented as `BASE_QUOTE`. Let `r[p,t]` be the log close-to-close return.
The currency return vector is estimated from the incidence system

`r[p,t] = c[base,t] - c[quote,t] + error[p,t]`

using least squares with the sum of latent currency returns fixed to zero. This symmetric gauge
avoids giving the reporting currency an artificial zero variance; all tradable currency-neutral
exposures are gauge-invariant. A day is eligible only when the available pair graph remains
connected and satisfies the configured coverage threshold. The residuals are retained as
diagnostics.

## 3. Frozen signals

### 3.1 Champion: medium-term momentum

For currency `i`, calculate the equal-weighted mean of trailing 21-, 63-, and 126-session
latent returns, each ending with a five-session skip. Cross-sectionally demean and scale the
result to unit gross score. This is the only directional component allowed to carry non-zero
weight before the confirmatory run.

### 3.2 Challenger: residual reversal

Calculate the negative trailing five-session latent currency return after removing the daily
cross-sectional mean. Winsorize scores at the cross-sectional 10th/90th percentiles, demean,
and scale to unit gross score. This rewrites H113 at the currency level, but it starts with
weight zero in the champion. It must be evaluated as a predeclared challenger and may not be
silently folded into the champion based on the same confirmatory interval.

### 3.3 Carry interface

Carry is the cross-sectionally demeaned base-minus-quote short-rate signal at the currency
level, lagged to the first session on which the rate was publicly available. It also starts
with weight zero. Enabling it requires an immutable point-in-time dataset with source,
observation timestamp, publication timestamp, tenor, and revision policy. Using today's rate
or a latest-value series for historical dates is prohibited. Carry is not an executable
`h117-v1` challenger while that dataset is absent; enabling it creates a separately versioned
candidate and cannot be selected on `h117-v1`'s confirmation interval.

### 3.4 Risk forecast

An expanding-window HAR-style model forecasts next-session latent squared close-to-close return
from daily, weekly, and monthly realized measures. Forecasts are clipped using values learned only
inside the training window. H110 motivates using persistent volatility only as a risk input, but
its accepted pair-range result is not evidence for this different latent-return model. H117 must
validate the overlay inside its own frozen confirmation, and its sign never changes a position's
direction.

A shrinkage covariance matrix of latent currency returns supplies portfolio risk. All model
fits at date `t` use data available at or before the close at `t`.

## 4. Construction and execution assumptions

The optimizer receives signal scores and produces currency exposures subject to these frozen
constraints:

- zero net currency exposure across the full currency universe;
- 10% annualized target volatility;
- maximum 0.75 absolute exposure per currency;
- maximum 0.35 absolute notional per pair;
- maximum 2.0 gross currency exposure;
- no target when covariance, connectivity, or observation coverage is invalid;
- five equal daily tranches for every target change.

The deterministic pair mapper minimizes unnecessary gross notional over the frozen pair graph.
It must reproduce the requested currency vector within numerical tolerance.

Historical simulation executes on the recorded first eligible bid/ask quote after the closed
candle decision. Shadow execution first freezes the target and then collects a fresh quote for
every pair; transition prices observed before target computation cannot be used as fills. The fill
model includes:

- executable side of the bid/ask;
- observed spread, plus a frozen slippage schedule;
- side-aware home-currency conversion at the contemporaneous executable graph (gain and loss
  factors are distinct; midpoint is used only for position value/risk sizing);
- realized and unrealized P&L;
- point-in-time broker instrument financing with long/short rates and the published weekday
  `daysCharged` schedule, selected from the latest vintage available when the holding interval
  begins so a later publication cannot rewrite an earlier charge;
- rollover booking even when no candle arrives exactly at the cutoff;
- forced end-of-test liquidation, reported separately from strategy exits.

Missing conversion or financing inputs make the affected decision ineligible. Currency-rate
differentials plus an assumed administration spread are labeled `rate_proxy` and cannot satisfy
the cost-complete gate. Inputs must not default to one or zero except in a named, separately
reported `cost_floor` sensitivity.

## 5. Confirmatory research design

The model specification, universe, code revision, data fingerprint, cost schedule, and date
boundaries are persisted before scoring. The historical period is split chronologically:

1. development: earliest 60%;
2. validation: next 20%, used once for implementation checks and frozen choices;
3. confirmation: final 20%, opened once for the signed-off `h117-v1` manifest.

Expanding or rolling fits occur inside those boundaries; observations never cross backward.
The report must include the champion, the residual-reversal challenger in isolation, an equal-risk
no-alpha control, pairwise momentum, sign-flipped signals, cash, and a spread/slippage stress grid.

Because daily returns and overlapping currency legs are dependent, inference uses a stationary
or moving-block bootstrap at the portfolio-day level and HAC statistics. IID pair-level
Pearson p-values are descriptive only. Report the number of dates, not the number of pair rows,
as the primary sample size.

## 6. Gates

### 6.1 Historical confirmation -> shadow

All gates are mandatory:

- at least 500 eligible daily decisions and at least two market regimes;
- positive net return after observed spread, frozen slippage, conversion, and financing;
- annualized net Sharpe at least 0.70;
- maximum drawdown no worse than 15%;
- block-bootstrap 95% confidence interval for mean net daily return excludes zero;
- net performance remains positive at 1.5x spread and slippage;
- no single latent currency factor contributes more than 40% of absolute directional market P&L
  (estimated from executable opening-to-opening panels and actual pre-trade notionals; pair P&L is
  not split mechanically between its labels);
- implementation parity tests pass and no unresolved look-ahead/data-quality findings remain;
- the champion beats the equal-risk no-alpha control after costs.

Failure rejects `h117-v1`. Thresholds and weights are not tuned on the confirmation period;
a changed model receives a new version and a new future confirmation interval.

### 6.2 Shadow -> broker practice

All gates are mandatory:

- at least 60 calendar days and 40 eligible forward decisions;
- zero duplicate decisions/fills and zero unreconciled restarts;
- at least 95% of expected daily decisions produced on time;
- realized paper costs and exposure remain within the frozen tolerances;
- positive net shadow P&L and no risk-limit breach;
- a human records the promotion decision and evidence snapshot.

Elapsed forward evidence cannot be backfilled. Passing historical tests never substitutes for
this gate.

### 6.3 Practice -> live

Not specified or authorized by H117. Harbor's existing live safety gates remain in force.

## 7. Persistence and reproducibility

Persist immutable rows for:

- model specification/version and lifecycle status;
- research-run manifest, data fingerprint, code revision, split boundaries, assumptions,
  metrics, controls, and diagnostics;
- point-in-time rates and financing inputs;
- each closed-candle decision, input fingerprint, target, and rejection reason;
- paper state, tranches, positions, cash, NAV, costs, and last processed candle;
- executions, conversions, financing events, and forced liquidations;
- forecast predictions before their outcomes and later realized scores.

Uniqueness keys must make candle replay and process restart idempotent. State restoration must
reproduce the next decision bit-for-bit.

## 8. Explicit external gates

Repository work can implement the model, simulator, persistence, tests, and reports. It cannot
manufacture either of these inputs:

1. trustworthy point-in-time historical broker financing vintages (instrument long/short rates
   plus weekday days-charged schedules); and
2. 60 calendar days of genuinely forward shadow observations.

Until rates are acquired, the runnable champion is momentum plus the H110 risk overlay and all
reported results must be labeled `carry_weight=0`. Until forward time accrues, the highest
permitted lifecycle state is `shadow`.
