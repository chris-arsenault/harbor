import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { PortfolioForwardTest } from "./PortfolioForwardTest";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

test("shows held-out, cost, and manual evidence gates without offering mutations", async () => {
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
    expect(requestUrl(input)).toBe("/api/portfolio/h117/status");
    return Promise.resolve(new Response(JSON.stringify(statusFixture), { status: 200 }));
  });

  renderWithClient(<PortfolioForwardTest />);

  const panel = await screen.findByRole("region", { name: "H117 portfolio forward test" });
  expect(await within(panel).findByText("h117@v1")).toBeInTheDocument();
  expect(within(panel).getByText("1 / 500")).toBeInTheDocument();
  expect(within(panel).getByText("Held-out 20% only")).toBeInTheDocument();
  expect(within(panel).getByText("JPY")).toBeInTheDocument();
  expect(within(panel).getByText("missing")).toBeInTheDocument();
  expect(within(panel).getByText("manual review")).toBeInTheDocument();
  expect(
    within(panel).getByText(
      "Practice promotion requires 60 calendar days, 40 eligible target decisions, and explicit human plus operational checks. This read-only panel never supplies those approvals."
    )
  ).toBeInTheDocument();
  expect(
    within(panel).queryByRole("button", { name: /start|promote|register/i })
  ).not.toBeInTheDocument();
  expect(fetchSpy).toHaveBeenCalledTimes(1);
});

function renderWithClient(ui: React.ReactElement) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

function requestUrl(input: string | URL | Request): string {
  if (typeof input === "string") {
    return input;
  }
  return input instanceof URL ? input.toString() : input.url;
}

const blockedCheck = (key: string, label: string) => ({
  key,
  label,
  passed: false,
  actual: 0,
  required: 1,
});

const statusFixture = {
  generated_at: "2026-07-10T12:00:00+00:00",
  model: {
    hypothesis: "H117",
    model_id: "h117",
    version: "v1",
    model_version: "h117@v1",
    fingerprint: "a".repeat(64),
    home_currency: "USD",
    universe: [
      "AUD_JPY",
      "AUD_USD",
      "EUR_GBP",
      "EUR_JPY",
      "EUR_USD",
      "GBP_JPY",
      "GBP_USD",
      "USD_JPY",
    ],
    currencies: ["AUD", "EUR", "GBP", "JPY", "USD"],
    tranche_count: 5,
    minimum_history_days: 131,
    default_weights: { momentum: 1, residual_reversal: 0, carry: 0 },
    risk_overlay: {
      model: "HAR-RV",
      mode: "expanding_ridge",
      version: "har-fixed-v1",
      target_annual_volatility: 0.1,
    },
  },
  repository: {
    registered: true,
    model_spec_id: 17,
    config_hash: "b".repeat(64),
    lifecycle_status: "research",
  },
  code_revision: { current: "abc123", registered: "abc123", known: true },
  data: {
    data_fingerprint: "c".repeat(64),
    aggregate_rows: {},
    synchronized_days: 140,
    excluded_days: 0,
    blocking_excluded_days: 0,
    exclusion_reasons: {},
    from: "2025-01-02",
    to: "2025-07-16",
    eligible_from: "2025-07-04T21:00:00+00:00",
    eligible_to: "2025-07-14T21:00:00+00:00",
    usable_decisions: 7,
    split: {
      development_decisions: 5,
      validation_decisions: 1,
      confirmation_decisions: 1,
      policy: "chronological_60_20_20",
    },
  },
  rates: {
    mode: "point_in_time_vintages",
    carry_signal_enabled: false,
    required_for: ["financing_costs", "future_carry_signal"],
    eligible_start: "2025-07-04T21:00:00+00:00",
    eligible_end: "2025-07-14T21:00:00+00:00",
    coverage: [
      {
        currency: "AUD",
        observation_count: 10,
        min_observation_ts: "2024-01-01T00:00:00+00:00",
        min_published_ts: "2024-01-01T00:00:00+00:00",
        max_published_ts: "2026-01-01T00:00:00+00:00",
        available_at_eligible_start: true,
        fresh_at_eligible_end: true,
      },
      {
        currency: "JPY",
        observation_count: 0,
        min_observation_ts: null,
        min_published_ts: null,
        max_published_ts: null,
        available_at_eligible_start: false,
        fresh_at_eligible_end: false,
      },
    ],
    missing_at_eligible_start: ["JPY"],
    stale_at_eligible_end: ["JPY"],
    maximum_staleness_days: 45,
    manifest_consistency: "source_and_tenor_consistency_required_at_run_creation",
    broker_financing: {
      manifest: null,
      coverage: [],
      missing_at_eligible_start: [
        "AUD_JPY",
        "AUD_USD",
        "EUR_GBP",
        "EUR_JPY",
        "EUR_USD",
        "GBP_JPY",
        "GBP_USD",
        "USD_JPY",
      ],
      stale_at_eligible_end: [],
      maximum_staleness_days: 7,
    },
    cost_complete: false,
  },
  research: {
    registered: true,
    lifecycle_status: "research",
    run_count: 0,
    passed_run_count: 0,
    latest_run: null,
  },
  shadow: {
    run_count: 0,
    latest_run: null,
    elapsed_calendar_days: 0,
    decision_count: 0,
    target_decision_count: 0,
    fill_count: 0,
    financing_event_count: 0,
  },
  gates: {
    known_code_revision: { passed: true, status: "ready", checks: [] },
    point_in_time_rates: {
      passed: false,
      status: "blocked",
      checks: [blockedCheck("cost_complete_rates", "Point-in-time rate coverage")],
    },
    historical_confirmation: {
      passed: false,
      status: "blocked",
      checks: [blockedCheck("confirmation_decisions", "Eligible confirmation decisions")],
    },
    shadow_to_practice: {
      passed: false,
      status: "blocked",
      manual_checks_status: "not_evaluated",
      checks: [
        blockedCheck("forward_duration", "Forward shadow duration"),
        blockedCheck("human_approval", "Human approval is recorded at promotion"),
      ],
    },
  },
};
