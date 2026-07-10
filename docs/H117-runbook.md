# H117 confirmation and shadow runbook

H117 is the only current candidate intended for the new portfolio path. It is not yet evidence
approved. H110 is a volatility result, H113 is weak gross directional evidence, and neither is a
paper-trading model by itself.

## What must exist first

1. Quality-complete bid/ask M1 history for the eight frozen pairs. H117 uses OANDA's executable
   17:05-16:59 New York session and never fills during the daily break.
2. Enough synchronized history for the final 20% to contain 500 portfolio decisions. With the
   frozen split, this means at least 2,500 usable decisions plus model warm-up and liquidation
   rows.
3. Immutable broker financing vintages for every pair and scoring date: observation/publication
   timestamps, long and short annualized rates, and the weekday `daysCharged` schedule. Load these
   through `portfolio_repository.record_financing_observation`; currency-rate differentials are
   only a non-promotable proxy.
4. A deployed, known Git revision and revision-bound `make ci` evidence with no unresolved
   look-ahead or data-quality finding.

## Open the one confirmation attempt

Register the frozen model once:

```http
POST /api/portfolio/h117/register
{"actor":"researcher"}
```

Then submit the predeclared interval. The first successfully opened run seals this model version;
a different run key or shifted interval is rejected rather than becoming another chance to search
the same history.

```http
POST /api/portfolio/h117/confirmation
{
  "run_key": "h117-v1-confirmation-1",
  "start": "2014-01-01T00:00:00+00:00",
  "end": "2026-01-01T00:00:00+00:00",
  "initial_nav_home": "100000",
  "financing_policy": {
    "mode": "broker_point_in_time",
    "source": "oanda-v20-financing-v1",
    "tenor": "broker",
    "admin_spread_bps": "0",
    "max_staleness_days": 7
  },
  "implementation_evidence": {
    "code_revision": "<deployed-git-sha>",
    "verification_command": "make ci",
    "passed": true,
    "recorded_at": "<verification-timestamp>",
    "unresolved_findings": []
  }
}
```

The suite scores the frozen medium-term latent-currency momentum champion, residual reversal,
direct-pair momentum, a fixed equal-risk/no-alpha portfolio, sign flip, cash, and the cost-stress
grid. It persists the complete daily decisions, fills, P&L attribution, terminal liquidation, and
inference report. A failed confirmation rejects `h117-v1`; thresholds are not retuned on the final
20%.

## Start shadow only after a pass

```http
POST /api/portfolio/h117/shadow
{
  "research_run_id": 123,
  "run_key": "h117-v1-shadow-1",
  "history_start": "2014-01-01T00:00:00+00:00",
  "initial_nav_home": "100000",
  "financing_policy": {
    "mode": "broker_point_in_time",
    "source": "oanda-v20-financing-v1",
    "tenor": "broker",
    "admin_spread_bps": "0",
    "max_staleness_days": 7
  },
  "actor": "researcher",
  "reason": "frozen confirmation passed"
}
```

At the daily close the adapter waits until all closed panels are persisted, freezes the target,
and only then accepts a new executable quote from every pair. A checkpoint writes its decision,
fills, financing, accounting diagnostics, snapshot, and next state atomically. The status surface
is read-only:

```http
GET /api/portfolio/h117/status
```

Broker-practice promotion remains blocked until at least 60 real calendar days, 40 eligible target
decisions, positive net shadow P&L, 95% on-time production, zero duplicates/unreconciled restarts or
risk breaches, exposure/cost checks, and an explicit human evidence record. Historical timestamps
cannot satisfy this forward gate.
