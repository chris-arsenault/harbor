import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { fetchJob } from "./jobs";
import type { JobStatus } from "./jobs";

export const JOB_POLL_MS = 2_000;

type JobMutationOptions<TResult> = {
  readonly onSuccess?: (result: TResult, job: JobStatus<TResult>) => void | Promise<void>;
};

export function activeJob(status?: string | null): boolean {
  return status === "queued" || status === "running";
}

function jobFailure(status: JobStatus | null | undefined): Error | null {
  if (status?.status !== "failed") {
    return null;
  }
  return new Error(status.error?.message ?? "job failed");
}

export async function waitForJobResult<TResult>(
  job: JobStatus<TResult>,
  queryClient: QueryClient
): Promise<TResult> {
  let current = job;
  queryClient.setQueryData(["job", job.job_id], current);
  while (activeJob(current.status)) {
    await new Promise((resolve) => window.setTimeout(resolve, JOB_POLL_MS));
    current = await fetchJob<TResult>(job.job_id);
    queryClient.setQueryData(["job", job.job_id], current);
  }
  if (current.status === "failed") {
    throw jobFailure(current) ?? new Error("job failed");
  }
  if (current.status === "cancelled") {
    throw new Error("job cancelled");
  }
  if (current.result === null) {
    throw new Error("job completed without a result");
  }
  return current.result;
}

export function useJobMutation<TResult, TVariables>(
  mutationFn: (variables: TVariables) => Promise<JobStatus<TResult>>,
  options: JobMutationOptions<TResult> = {}
) {
  const queryClient = useQueryClient();
  const onSuccess = options.onSuccess;
  const [jobId, setJobId] = useState<string | null>(null);
  const [asyncPending, setAsyncPending] = useState(false);
  const mutation = useMutation({
    mutationFn,
    onSuccess: (job) => {
      setJobId(job.job_id);
      queryClient.setQueryData(["job", job.job_id], job);
    },
  });
  const job = useQuery({
    queryKey: ["job", jobId],
    queryFn: () => {
      if (jobId === null) {
        throw new Error("job id is required");
      }
      return fetchJob<TResult>(jobId);
    },
    enabled: jobId !== null,
    refetchInterval: (query) => (activeJob(query.state.data?.status) ? JOB_POLL_MS : false),
  });
  const status = job.data ?? mutation.data ?? null;
  const completedResult = status?.status === "succeeded" ? status.result : null;
  const error = mutation.error ?? job.error ?? jobFailure(status);

  useEffect(() => {
    if (status?.status !== "succeeded" || status.result === null) {
      return;
    }
    void onSuccess?.(status.result, status);
  }, [onSuccess, status]);

  return useMemo(
    () => ({
      ...mutation,
      job: status,
      data: completedResult,
      error,
      isPending: mutation.isPending || asyncPending || activeJob(status?.status),
      mutate: mutation.mutate,
      mutateAsync: async (variables: TVariables) => {
        setAsyncPending(true);
        try {
          const submitted = await mutation.mutateAsync(variables);
          setJobId(submitted.job_id);
          return await waitForJobResult(submitted, queryClient);
        } finally {
          setAsyncPending(false);
        }
      },
    }),
    [asyncPending, completedResult, error, mutation, queryClient, status]
  );
}
