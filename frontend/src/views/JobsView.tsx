import { useJobsOverviewQuery } from "../api/hooks";
import type { JobStatus, JobStatusValue } from "../api/jobs";
import { EmptyState, Panel, Tag, ViewHead } from "../ui/primitives";

function statusTone(status: JobStatusValue): "up" | "down" | "warn" | "info" | "muted" {
  if (status === "succeeded") {
    return "up";
  }
  if (status === "failed" || status === "cancelled") {
    return "down";
  }
  if (status === "running") {
    return "info";
  }
  return "warn";
}

function fmtMs(value: unknown): string {
  const ms = Number(value ?? 0);
  if (!Number.isFinite(ms) || ms <= 0) {
    return "0s";
  }
  if (ms < 60_000) {
    return `${(ms / 1000).toFixed(1)}s`;
  }
  return `${Math.floor(ms / 60_000)}m ${Math.floor((ms % 60_000) / 1000)}s`;
}

function fmtNum(value: unknown, digits = 1): string {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(digits) : "-";
}

function fmtProgressValue(value: unknown): string | null {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return null;
}

function progressText(job: JobStatus): string {
  const stage = fmtProgressValue(job.progress.stage ?? job.progress.detail);
  const current = job.progress.current;
  const total = job.progress.total;
  const count =
    typeof current === "number" && typeof total === "number" ? ` ${current}/${total}` : "";
  return stage ? `${stage}${count}` : "-";
}

function related(job: JobStatus): string {
  if (!job.related_type || !job.related_id) {
    return "-";
  }
  return `${job.related_type}:${job.related_id}`;
}

function JobTable({ jobs }: { readonly jobs: JobStatus[] }) {
  if (jobs.length === 0) {
    return <EmptyState glyph="▤" title="No jobs recorded" />;
  }
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>Kind</th>
            <th>Status</th>
            <th>Progress</th>
            <th className="num">Elapsed</th>
            <th className="num">CPU</th>
            <th className="num">RSS</th>
            <th className="num">Peak</th>
            <th>Related</th>
            <th>Updated</th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => (
            <tr key={job.job_id}>
              <td className="cell-strong">{job.kind}</td>
              <td>
                <Tag tone={statusTone(job.status)}>{job.status}</Tag>
              </td>
              <td className="mute">{progressText(job)}</td>
              <td className="num">{fmtMs(job.resources.elapsed_ms)}</td>
              <td className="num">{fmtNum(job.resources.cpu_seconds, 2)}s</td>
              <td className="num">{fmtNum(job.resources.rss_mb)} MB</td>
              <td className="num">{fmtNum(job.resources.peak_rss_mb)} MB</td>
              <td className="mute">{related(job)}</td>
              <td className="mute">{job.updated_at?.slice(0, 19).replace("T", " ") ?? "-"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function JobsView() {
  const jobs = useJobsOverviewQuery({ limit: 100 });
  const summary = jobs.data?.summary;
  const note = summary
    ? `${summary.running ?? 0} running, ${summary.queued ?? 0} queued, ${summary.failed ?? 0} failed`
    : "Loading jobs";
  return (
    <section className="view" aria-label="Jobs">
      <ViewHead
        kicker="System"
        title="Jobs"
        sub="Persisted backend work queue with progress and process resource usage."
      />
      <Panel title="Job queue" note={note} label="Job queue">
        <JobTable jobs={jobs.data?.jobs ?? []} />
      </Panel>
    </section>
  );
}
