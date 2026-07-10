import { useH117PortfolioStatusQuery } from "../../api/hooks";
import type {
  H117PortfolioStatus,
  PortfolioGate,
  PortfolioRateCoverage,
} from "../../api/portfolioTypes";
import { fmtDate, fmtInt, fmtNum, titleCase } from "../../ui/format";
import { EmptyState, Notice, Panel, StatTile, Tag } from "../../ui/primitives";

const CONFIRMATION_MINIMUM = 500;
const SHADOW_DAYS_MINIMUM = 60;
const SHADOW_DECISIONS_MINIMUM = 40;

function gateTone(gate: PortfolioGate): "up" | "warn" {
  return gate.passed ? "up" : "warn";
}

function gateLabel(gate: PortfolioGate): string {
  if (gate.passed) {
    return "ready";
  }
  return gate.manual_checks_status === "not_evaluated" ? "manual review" : "blocked";
}

function isPortfolioGate(value: unknown): value is PortfolioGate {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const gate = value as Partial<PortfolioGate>;
  return typeof gate.passed === "boolean" && Array.isArray(gate.checks);
}

function hasRequiredGates(gates: H117PortfolioStatus["gates"] | undefined): boolean {
  if (!gates) {
    return false;
  }
  return [
    gates.known_code_revision,
    gates.point_in_time_rates,
    gates.historical_confirmation,
    gates.shadow_to_practice,
  ].every(isPortfolioGate);
}

function hasRequiredSections(candidate: Partial<H117PortfolioStatus>): boolean {
  const sections = [
    candidate.repository,
    candidate.code_revision,
    candidate.data?.split,
    candidate.research,
    candidate.shadow,
  ];
  return (
    sections.every(Boolean) &&
    Array.isArray(candidate.rates?.coverage) &&
    Array.isArray(candidate.rates?.broker_financing?.coverage)
  );
}

function isH117Status(value: unknown): value is H117PortfolioStatus {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const candidate = value as Partial<H117PortfolioStatus>;
  return Boolean(
    candidate.model?.hypothesis === "H117" &&
    Array.isArray(candidate.model.universe) &&
    hasRequiredSections(candidate) &&
    hasRequiredGates(candidate.gates)
  );
}

function lifecycleTone(
  lifecycle: string | null,
  registered: boolean
): "up" | "down" | "warn" | "info" | "beam" {
  if (!registered) {
    return "warn";
  }
  if (lifecycle === "practice") {
    return "up";
  }
  if (lifecycle === "rejected" || lifecycle === "retired") {
    return "down";
  }
  return lifecycle === "shadow" ? "beam" : "info";
}

function runTone(status: string): "up" | "down" | "info" | "beam" {
  if (status === "passed" || status === "promoted") {
    return "up";
  }
  if (status === "failed" || status === "stopped") {
    return "down";
  }
  return status === "shadow" || status === "running" ? "beam" : "info";
}

function RefreshButton({
  pending,
  onRefresh,
}: {
  readonly pending: boolean;
  readonly onRefresh: () => void;
}) {
  return (
    <button type="button" className="btn btn--ghost btn--sm" disabled={pending} onClick={onRefresh}>
      Refresh
    </button>
  );
}

function GateTable({ status }: { readonly status: H117PortfolioStatus }) {
  const rows: Array<[string, PortfolioGate]> = [
    ["Known code revision", status.gates.known_code_revision],
    ["Broker financing", status.gates.point_in_time_rates],
    ["Historical confirmation", status.gates.historical_confirmation],
    ["Shadow → practice", status.gates.shadow_to_practice],
  ];
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>Gate</th>
            <th>Status</th>
            <th>Blocking checks</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, gate]) => {
            const blockers = gate.checks.filter((check) => !check.passed);
            return (
              <tr key={label}>
                <td className="cell-strong">{label}</td>
                <td>
                  <Tag tone={gateTone(gate)}>{gateLabel(gate)}</Tag>
                </td>
                <td className="mute">
                  {blockers.length ? blockers.map((check) => check.label).join(" · ") : "None"}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function rateCoverageLabel(row: PortfolioRateCoverage): string {
  if (!row.available_at_eligible_start) {
    return "missing";
  }
  return row.fresh_at_eligible_end ? "covered" : "stale";
}

function RateCoverage({ status }: { readonly status: H117PortfolioStatus }) {
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>Currency</th>
            <th className="num">Vintages</th>
            <th>First published</th>
            <th>Window coverage</th>
          </tr>
        </thead>
        <tbody>
          {status.rates.coverage.map((row) => (
            <tr key={row.currency}>
              <td className="cell-strong">{row.currency}</td>
              <td className="num">{fmtInt(row.observation_count)}</td>
              <td>{fmtDate(row.min_published_ts)}</td>
              <td>
                <Tag
                  tone={
                    row.available_at_eligible_start && row.fresh_at_eligible_end ? "up" : "warn"
                  }
                >
                  {rateCoverageLabel(row)}
                </Tag>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function StatusTiles({ status }: { readonly status: H117PortfolioStatus }) {
  const confirmation = status.data.split.confirmation_decisions;
  return (
    <div className="tiles tiles--tight">
      <StatTile
        label="Frozen model"
        value={status.model.model_version}
        sub={`${status.model.universe.length} pairs · ${status.model.tranche_count} tranches`}
      />
      <StatTile
        label="Usable decisions"
        value={fmtInt(status.data.usable_decisions)}
        sub={`${fmtInt(status.data.synchronized_days)} synchronized days`}
      />
      <StatTile
        label="Confirmation"
        value={`${fmtInt(confirmation)} / ${fmtInt(CONFIRMATION_MINIMUM)}`}
        tone={confirmation >= CONFIRMATION_MINIMUM ? "up" : "warn"}
        sub="Held-out 20% only"
      />
      <StatTile
        label="Shadow evidence"
        value={`${fmtInt(status.shadow.elapsed_calendar_days)}d · ${fmtInt(
          status.shadow.target_decision_count
        )}`}
        tone={status.gates.shadow_to_practice.passed ? "up" : "warn"}
        sub={`${SHADOW_DAYS_MINIMUM}d · ${SHADOW_DECISIONS_MINIMUM} targets required`}
      />
    </div>
  );
}

function ModelSummary({ status }: { readonly status: H117PortfolioStatus }) {
  const weights = status.model.default_weights;
  const lifecycle = status.repository.lifecycle_status ?? "unregistered";
  return (
    <div className="stack">
      <div className="row">
        <Tag tone={lifecycleTone(status.repository.lifecycle_status, status.repository.registered)}>
          {lifecycle}
        </Tag>
        <Tag tone={status.research.passed_run_count > 0 ? "up" : "muted"}>
          {fmtInt(status.research.passed_run_count)} passed research
        </Tag>
        <Tag tone={status.shadow.latest_run ? runTone(status.shadow.latest_run.status) : "muted"}>
          {status.shadow.latest_run?.status ?? "no shadow run"}
        </Tag>
      </div>
      <p className="mute">
        Default alpha weights: momentum {fmtNum(weights.momentum, 2)} · residual reversal{" "}
        {fmtNum(weights.residual_reversal, 2)} · carry {fmtNum(weights.carry, 2)}. The{" "}
        {status.model.risk_overlay.model} targets{" "}
        {fmtNum(status.model.risk_overlay.target_annual_volatility * 100, 0)}% annual volatility.
        H110 motivates the risk-only use of volatility persistence, but this latent squared-return
        model must earn its own H117 confirmation.
      </p>
      <p className="mute">
        Universe: {status.model.universe.join(", ")}. Fingerprint{" "}
        <code title={status.model.fingerprint}>{status.model.fingerprint.slice(0, 12)}</code>; code{" "}
        <code>{status.code_revision.current}</code>.
      </p>
    </div>
  );
}

function exclusionSummary(reasons: Record<string, number>): string {
  return Object.entries(reasons)
    .map(([reason, count]) => `${titleCase(reason)}: ${count}`)
    .join(", ");
}

function PreflightContent({ status }: { readonly status: H117PortfolioStatus }) {
  const exclusions = Object.entries(status.data.exclusion_reasons);
  const exclusionsText = exclusionSummary(status.data.exclusion_reasons);
  return (
    <div className="stack">
      <StatusTiles status={status} />
      <ModelSummary status={status} />
      <GateTable status={status} />
      <div className="duo">
        <div className="stack">
          <h3>Rate coverage</h3>
          <RateCoverage status={status} />
          <p className="mute">
            Currency rates are reserved for a future carry challenger. A cost-complete run instead
            requires one immutable broker-instrument financing source with long/short rates and
            weekday days-charged schedules; covered instruments:{" "}
            {fmtInt(
              status.rates.broker_financing.coverage.filter(
                (row) => row.available_at_eligible_start && row.fresh_at_eligible_end
              ).length
            )}
            /{fmtInt(status.model.universe.length)}.
          </p>
        </div>
        <div className="stack">
          <h3>Evidence boundaries</h3>
          <p className="mute">
            Data {fmtDate(status.data.from)} → {fmtDate(status.data.to)}; eligible decisions{" "}
            {fmtDate(status.data.eligible_from)} → {fmtDate(status.data.eligible_to)}.
          </p>
          <p className="mute">
            Excluded days: {fmtInt(status.data.excluded_days)}
            {exclusions.length ? ` (${exclusionsText})` : ""}.
          </p>
          <Notice>
            Historical confirmation requires at least 500 held-out decisions, zero partial or
            quality-failed days, and cost-complete point-in-time rates. Full-universe market
            closures are reported and skipped without forward-filling.
          </Notice>
          <Notice>
            Practice promotion requires 60 calendar days, 40 eligible target decisions, and explicit
            human plus operational checks. This read-only panel never supplies those approvals.
          </Notice>
        </div>
      </div>
    </div>
  );
}

export function PortfolioForwardTest() {
  const query = useH117PortfolioStatusQuery();
  const status = isH117Status(query.data) ? query.data : null;
  return (
    <Panel
      title="H117 portfolio forward test"
      note={status ? gateLabel(status.gates.historical_confirmation) : "preflight"}
      label="H117 portfolio forward test"
      actions={<RefreshButton pending={query.isFetching} onRefresh={() => void query.refetch()} />}
    >
      {query.error ? <Notice tone="error">{query.error.message}</Notice> : null}
      {status ? (
        <PreflightContent status={status} />
      ) : (
        <EmptyState
          glyph="◎"
          title={query.isLoading ? "Loading H117 preflight" : "H117 status unavailable"}
          hint="The status endpoint reads persisted evidence without starting a research run."
        />
      )}
    </Panel>
  );
}
