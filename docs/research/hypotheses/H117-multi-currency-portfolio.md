# H117 - Multi-currency momentum portfolio with volatility scaling

- Status: active / frozen confirmation required
- Created: 2026-07-10
- Build spec: `docs/specs/H117-multi-currency-portfolio-forward-test.md`

## Hypothesis

A slow, currency-neutral portfolio built from medium-term latent currency momentum can retain
positive returns after realistic FX trading costs. Volatility persistence, motivated but not
validated by H110 for this exact latent-return model, may improve risk consistency when used for
sizing, while short-horizon residual reversal (H113)
is a separately scored challenger rather than assumed alpha.

## Economic rationale

FX trends can persist as information and positioning adjust gradually, while constructing the
signal at the latent-currency level avoids counting correlated pair legs as independent bets.
Slow turnover gives the signal a better chance of surviving spreads, slippage, conversion, and
financing than the current intraday sweep family.

## Falsification

Reject `h117-v1` if it fails any predeclared historical gate, if its result is concentrated in
one currency or regime, or if it does not survive the cost stress. Do not repair a failed
confirmation by tuning on that interval. A materially changed candidate needs a new version
and untouched future evidence.

## Current evidence

None for this exact model. H110 supports the decision to treat volatility as risk rather than
direction, but does not validate H117's latent squared-return forecast. H113's weak gross result
motivates the challenger but is not evidence that H117 is profitable.
