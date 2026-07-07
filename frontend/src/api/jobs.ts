import { apiGet, apiPost } from "./client";

export type JobStatusValue = "queued" | "running" | "succeeded" | "failed" | "cancelled";

export interface JobResources {
  elapsed_ms?: number;
  cpu_seconds?: number;
  rss_mb?: number | null;
  peak_rss_mb?: number | null;
  [key: string]: unknown;
}

export interface JobStatus<TResult = unknown> {
  job_id: string;
  kind: string;
  status: JobStatusValue;
  priority: number;
  dedupe_key: string | null;
  params: Record<string, unknown>;
  progress: Record<string, unknown>;
  result: TResult | null;
  error: { message?: string; type?: string; traceback?: string } | null;
  resources: JobResources;
  created_by: string | null;
  worker_id: string | null;
  related_type: string | null;
  related_id: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string | null;
}

export interface JobListResponse {
  jobs: JobStatus[];
  summary: Record<JobStatusValue, number>;
}

export interface JobEvent {
  id: number;
  job_id: string;
  ts: string | null;
  level: string;
  event_type: string;
  message: string;
  data: Record<string, unknown>;
}

export interface JobEventsResponse {
  events: JobEvent[];
}

export function fetchJobs(params: { limit?: number; status?: string; kind?: string } = {}) {
  const search = new URLSearchParams();
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params.status) {
    search.set("status", params.status);
  }
  if (params.kind) {
    search.set("kind", params.kind);
  }
  const query = search.toString();
  return apiGet<JobListResponse>(query ? `/api/jobs?${query}` : "/api/jobs");
}

export function submitJob(payload: {
  kind: string;
  params?: Record<string, unknown>;
  priority?: number;
  dedupe_key?: string | null;
}) {
  return apiPost<JobStatus>("/api/jobs", payload);
}

export function fetchJob<TResult = unknown>(jobId: string) {
  return apiGet<JobStatus<TResult>>(`/api/jobs/${jobId}`);
}

export function fetchJobEvents(jobId: string) {
  return apiGet<JobEventsResponse>(`/api/jobs/${jobId}/events`);
}

export function cancelJob(jobId: string) {
  return apiPost<JobStatus>(`/api/jobs/${jobId}/cancel`);
}
