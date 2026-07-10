# Architecture

Harbor runs as an Ahara TrueNAS LAN service at `http://192.168.66.3:30091/`. The deployable system consists of a Python backend container, a React frontend container, TrueNAS PostgreSQL state, and Ahara platform deployment through Komodo.

## Components

| Component | Current Role |
| ---- | ---- |
| Python backend | PostgreSQL persistence, raw OANDA read path, quality-gated bid/ask candle ingestion, pure single-instrument strategy decisions, a pure multi-currency portfolio core, deterministic backtest/paper simulators, offline confirmation/optimizer studies, restart-safe shadow state, Lab APIs, Config audit, Events, guarded OANDA practice execution/reconciliation, readiness, observability REST endpoints, and `/ws` |
| React frontend | Full product UI: Dashboard, Trades, Backtests, Lab optimizer workflow, Config, Events, and Operations. The UI signs users into the shared Ahara Cognito pool, sends the access token on REST/WebSocket calls, renders server-authored facts, launches experiments/tuning runs, handles guarded practice controls, and exposes LAN deployment/readiness facts without recomputing strategy or broker truth. |
| TrueNAS PostgreSQL | Durable candles, sessions, sweeps, FVGs, signals, trades, broker transactions, equity snapshots, events, config, backtests, optimization trials/variants, immutable portfolio specifications/research runs/forecasts/rates, and transactional portfolio paper decisions/fills/snapshots/state |
| Ahara platform | CI, GHCR images, Komodo deploy, SSM-backed secrets, TrueNAS DB registration, and LAN-published TrueNAS compose |

The frontend container serves the LAN entrypoint, generates Cognito runtime config from SSM-backed environment variables, proxies `/api/` and `/ws` to the backend, exposes cheap `/health`, and proxies backend `/ready` for deployment smoke checks. Harbor does not publish a reverse-proxy route or public internet endpoint. `/api/*` and `/ws` require a valid Harbor Cognito app token; `/health`, `/ready`, and `/version` stay open for container health and deploy verification.

## Architecture Rules

- The pure strategy core is a deterministic function over closed-candle history, session levels, strategy state, risk context, instrument rules, and config.
- The pure portfolio core is a deterministic function over synchronized closed daily panels,
  explicit point-in-time carry/financing, a frozen model specification, and prior immutable state.
  Historical confirmation and shadow paper execution use the same target, tranche, conversion,
  cost, mark-to-market, and liquidation paths. H117 panels follow OANDA's 17:05-16:59 New York
  executable FX session; a shadow target is frozen before the adapter accepts fresh execution
  quotes.
- Runtime services adapt external concerns into the core: feed builds closed candles, risk can veto entries, the backtester simulates fills over recorded fixtures, the optimizer runs Optuna TPE trials through the backtester, the shadow paper engine runs paper variants over one closed-candle stream, and persistence records facts.
- Optimizer scoring is walk-forward and out-of-sample. M8 keeps live-forward data separation: optimizer paths read closed candles and optimizer tables without `variant_trades`; paper-forward reads active `variants` plus closed live candles; Lab live-forward scoring reads `variant_trades`.
- Server-side marker data is authoritative for the UI; the frontend renders overlays and does not recompute strategy signals.
- M7 observability is read-only. `GET /api/status`, `GET /api/levels`, `GET /api/candles`, `GET /api/markers`, `GET /api/events`, and `/ws` expose persisted/server-authored facts to the dashboard without broker calls, config mutation, trading-enable mutation, flatten actions, optimizer APIs, or live credentials.
- M8 Lab endpoints are `POST /api/optimize`, `GET /api/optimize/{study_id}`, `GET /api/variants`, `POST /api/variants`, and `POST /api/variants/{variant_id}/retire`. They are paper-only and do not expose live config promotion, OANDA order placement, trading-enable mutation, flatten actions, alerts, or deployment changes.
- M9 adds OANDA practice execution for exactly one `promoted` variant through `POST /api/variants/{variant_id}/promote`, `POST /api/control/trading`, and `POST /api/control/flatten`. Practice trading uses attached stop-loss/take-profit orders, idempotent signal ids, broker transaction dedupe, open trade/position reconciliation, NY-close/manual flatten, daily-loss kill switch, and ntfy alerts behind the notifier boundary.
- M10 exposes Trades, Backtests, optimizer/tuning studies, paper variants, Config, Events, and Operations in the web UI. Config edits are diffed, confirmed, validated, and audited. Events include structured detail and daily summaries. Operations remains practice-only and LAN-only.
- OANDA integration uses the official REST and streaming endpoints through an async client boundary. OANDA practice execution is enabled; live trading remains outside the validated path and still requires multiple explicit runtime gates.
- Forward testing is operational validation after M10, not a build milestone. The Forward-Test Validation Plan in `docs/forward-test-validation.md` defines the evidence required before any live enablement discussion.
- H117 uses a separate `research -> shadow -> practice` evidence lifecycle. Historical
  confirmation requires the frozen 60/20/20 protocol and all cost/data gates; practice promotion
  additionally requires 60 calendar days, 40 decisions, positive NAV, and explicit human and
  operational evidence. H117 does not authorize live trading.

## Decisions

- [ADR-0001](adr/0001-true-nas-platform-deployment.md) records the Ahara TrueNAS deployment shape.
- [ADR-0002](adr/0002-python-fastapi-backend.md) records the Python backend choice.
- [ADR-0003](adr/0003-pure-closed-candle-strategy-core.md) records the pure closed-candle strategy core.
- [ADR-0004](adr/0004-raw-async-oanda-client.md) records the OANDA client boundary.
- [ADR-0005](adr/0005-base-rate-edge-gate.md) records the base-rate evidence gate.
- [ADR-0006](adr/0006-bid-ask-fill-realism.md) records bid/ask fill realism.
- [ADR-0007](adr/0007-research-first-strategy-evolution.md) records paper-first strategy evolution.
- [ADR-0008](adr/0008-multi-currency-portfolio-research-core.md) records the H117 portfolio path.
