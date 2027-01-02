import { useEffect, useRef, useState } from "react";
import { ApiError, streamJob } from "../api/client";
import type { Job } from "../api/types";

export const RETRY_MS = 3000;
export const MAX_CONSECUTIVE_ERRORS = 5;

export interface JobEventsState {
  job: Job | null;
  /** Set when following stopped without reaching complete/failed. */
  error: string | null;
  /** Set while it keeps trying after a transient error. */
  warning: string | null;
}

const finished = (job: Job | null) => job?.status === "complete" || job?.status === "failed";

/**
 * Follows GET /jobs/{id}/events (server-sent events) until the job is
 * complete or failed. The server ends a stream now and then (after 10
 * minutes, or when that API process shuts down); it is reopened at once,
 * on whichever process answers, and starts with the job's current state.
 * A dropped connection is retried after RETRY_MS; MAX_CONSECUTIVE_ERRORS in
 * a row, or a 404, stops it.
 */
export function useJobEvents(jobId: string | undefined): JobEventsState {
  const [state, setState] = useState<JobEventsState>({ job: null, error: null, warning: null });
  const failures = useRef(0);

  useEffect(() => {
    if (!jobId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let last: Job | null = null;
    failures.current = 0;
    setState({ job: null, error: null, warning: null });

    const follow = async () => {
      const opened = Date.now();
      try {
        await streamJob(
          jobId,
          (job) => {
            last = job;
            failures.current = 0;
            setState({ job, error: null, warning: null });
          },
          controller.signal,
        );
        if (controller.signal.aborted || finished(last)) return;
        // The server ended the stream early: open it again, at once unless
        // it ended straight away (then after RETRY_MS, never in a tight loop)
        timer = setTimeout(follow, Date.now() - opened >= RETRY_MS ? 0 : RETRY_MS);
        return;
      } catch (err) {
        if (controller.signal.aborted) return;
        if (err instanceof ApiError && err.status === 404) {
          setState((s) => ({ ...s, error: "This evaluation job doesn't exist.", warning: null }));
          return;
        }
        failures.current += 1;
        const message = err instanceof Error ? err.message : "Unknown error";
        if (failures.current >= MAX_CONSECUTIVE_ERRORS) {
          setState((s) => ({ ...s, error: `Stopped following progress: ${message}`, warning: null }));
          return;
        }
        setState((s) => ({ ...s, warning: `Having trouble reaching the server — retrying. (${message})` }));
      }
      timer = setTimeout(follow, RETRY_MS);
    };

    follow();
    return () => {
      controller.abort();
      if (timer) clearTimeout(timer);
    };
  }, [jobId]);

  return state;
}
