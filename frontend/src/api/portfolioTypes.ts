export interface PortfolioGateCheck {
  key: string;
  label: string;
  passed: boolean;
  actual: unknown;
  required: unknown;
  unit: string | null;
}

export interface PortfolioGate {
  passed: boolean;
  status: "ready" | "blocked";
  checks: PortfolioGateCheck[];
  manual_checks_status: "not_evaluated" | null;
}

export interface PortfolioRateCoverage {
  currency: string;
  observation_count: number;
  min_observation_ts: string | null;
  min_published_ts: string | null;
  max_published_ts: string | null;
  available_at_eligible_start: boolean;
  fresh_at_eligible_end: boolean;
}

export interface H117PortfolioStatus {
  generated_at: string;
  model: {
    hypothesis: "H117";
    model_id: string;
    version: string;
    model_version: string;
    fingerprint: string;
    home_currency: string;
    universe: string[];
    currencies: string[];
    tranche_count: number;
    minimum_history_days: number;
    default_weights: {
      momentum: number;
      residual_reversal: number;
      carry: number;
    };
    risk_overlay: {
      model: string;
      mode: string;
      version: string;
      target_annual_volatility: number;
    };
  };
  repository: {
    registered: boolean;
    model_spec_id: number | null;
    config_hash: string | null;
    lifecycle_status: string | null;
  };
  code_revision: {
    current: string;
    registered: string | null;
    known: boolean;
  };
  data: {
    data_fingerprint: string;
    aggregate_rows: Record<string, number>;
    synchronized_days: number;
    excluded_days: number;
    blocking_excluded_days: number;
    exclusion_reasons: Record<string, number>;
    from: string | null;
    to: string | null;
    eligible_from: string | null;
    eligible_to: string | null;
    usable_decisions: number;
    split: {
      development_decisions: number;
      validation_decisions: number;
      confirmation_decisions: number;
      policy: "chronological_60_20_20";
    };
  };
  rates: {
    mode: "point_in_time_vintages";
    carry_signal_enabled: boolean;
    required_for: string[];
    eligible_start: string | null;
    eligible_end: string | null;
    coverage: PortfolioRateCoverage[];
    missing_at_eligible_start: string[];
    stale_at_eligible_end: string[];
    maximum_staleness_days: number;
    manifest_consistency: string;
    broker_financing: {
      manifest: Record<string, unknown> | null;
      coverage: Array<{
        instrument: string;
        observation_count: number;
        min_published_ts: string | null;
        max_published_ts: string | null;
        available_at_eligible_start: boolean;
        fresh_at_eligible_end: boolean;
      }>;
      missing_at_eligible_start: string[];
      stale_at_eligible_end: string[];
      maximum_staleness_days: number;
    };
    cost_complete: boolean;
  };
  research: {
    registered: boolean;
    lifecycle_status: string | null;
    run_count: number;
    passed_run_count: number;
    latest_run: PortfolioResearchRun | null;
  };
  shadow: {
    run_count: number;
    latest_run: PortfolioShadowRun | null;
    elapsed_calendar_days: number;
    decision_count: number;
    target_decision_count: number;
    fill_count: number;
    financing_event_count: number;
  };
  gates: {
    known_code_revision: PortfolioGate;
    point_in_time_rates: PortfolioGate;
    historical_confirmation: PortfolioGate;
    shadow_to_practice: PortfolioGate;
  };
}

interface PortfolioResearchRun {
  id: number;
  run_key: string;
  status: string;
  created_ts: string | null;
  started_ts: string | null;
  finished_ts: string | null;
  data_fingerprint: string;
  code_revision: string;
  metrics: Record<string, unknown> | null;
  diagnostics: Record<string, unknown> | null;
  failure_reason: string | null;
}

interface PortfolioShadowRun {
  id: number;
  run_key: string;
  status: string;
  started_ts: string | null;
  ended_ts: string | null;
  last_decision_ts: string | null;
  state_version: number;
  latest_snapshot: Record<string, unknown> | null;
}
