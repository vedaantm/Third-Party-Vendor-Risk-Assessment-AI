import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { getReport } from "../api/client";
import type { EvaluationReport, EvaluationResult, Job } from "../api/types";
import { ErrorIcon, Spinner, WarningIcon } from "../components/Icons";
import ResultView from "../components/ResultView";
import { useJobPolling } from "../hooks/useJobPolling";

/** The job result has no per-agent evidence; the saved report does. */
function CompletedJob({ result }: { result: EvaluationResult }) {
  const [report, setReport] = useState<EvaluationReport | null>(null);
  const [reportError, setReportError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    getReport(result.evaluation_id, controller.signal)
      .then(setReport)
      .catch((err) => {
        if (!controller.signal.aborted)
          setReportError(`Per-analysis evidence couldn't be loaded (${err instanceof Error ? err.message : "error"}).`);
      });
    return () => controller.abort();
  }, [result.evaluation_id]);

  return <ResultView result={result} report={report} reportError={reportError} />;
}

function ProgressPanel({ job }: { job: Job | null }) {
  const progress = Math.max(0, Math.min(100, job?.progress ?? 0));
  return (
    <div className="card">
      <div className="flex items-baseline justify-between gap-4">
        <h1 className="text-lg font-semibold tracking-tight">
          Evaluating {job?.vendor_name ?? "vendor"}
        </h1>
        <span className="font-mono text-13 tabular-nums text-gray-900">{progress}%</span>
      </div>
      <div
        className="mt-5 h-1.5 w-full overflow-hidden rounded-full bg-gray-200"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={progress}
        aria-label="Evaluation progress"
      >
        <div className="h-full rounded-full bg-gray-1000 transition-[width] duration-500 motion-reduce:transition-none" style={{ width: `${progress}%` }} />
      </div>
      <div className="mt-4 flex items-center gap-2 text-sm text-gray-1000">
        <Spinner className="h-4 w-4 shrink-0 text-gray-900" />
        <p aria-live="polite">{job?.current_step ?? "Waiting for the evaluation to start…"}</p>
      </div>
      <p className="mt-2 text-13 text-gray-900">
        Status: {job?.status ?? "pending"}. This page updates every few seconds; you can leave it and find the result in History.
      </p>
    </div>
  );
}

export default function JobPage() {
  const { jobId } = useParams<{ jobId: string }>();
  const { job, error, warning } = useJobPolling(jobId);

  if (error) {
    return (
      <div className="mx-auto max-w-2xl">
        <div role="alert" className="note note-error p-5">
          <ErrorIcon className="note-icon text-red-900" />
          <div className="min-w-0">
            <p className="font-semibold">{error}</p>
            <Link to="/" className="btn-secondary btn-sm mt-4">Start a new evaluation</Link>
          </div>
        </div>
      </div>
    );
  }

  if (job?.status === "failed") {
    return (
      <div className="mx-auto max-w-2xl">
        <div role="alert" className="note note-error p-5">
          <ErrorIcon className="note-icon text-red-900" />
          <div className="min-w-0">
            <p className="font-semibold">The evaluation of {job.vendor_name} failed.</p>
            {job.error && <p className="mt-2 break-words font-mono text-xs">{job.error}</p>}
            <Link to="/" className="btn-secondary btn-sm mt-4">Start a new evaluation</Link>
          </div>
        </div>
      </div>
    );
  }

  if (job?.status === "complete" && job.result) {
    return <CompletedJob result={job.result} />;
  }

  return (
    <div className="mx-auto max-w-2xl space-y-3">
      <ProgressPanel job={job} />
      {warning && (
        <p className="note note-warning">
          <WarningIcon className="note-icon text-amber-900" />
          <span>{warning}</span>
        </p>
      )}
    </div>
  );
}
