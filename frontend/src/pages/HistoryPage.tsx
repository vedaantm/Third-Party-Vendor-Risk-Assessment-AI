import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listEvaluations } from "../api/client";
import type { EvaluationSummary } from "../api/types";
import { ErrorIcon, Spinner } from "../components/Icons";
import RecommendationBadge from "../components/RecommendationBadge";
import { formatDate, formatPercent, formatScore } from "../lib/format";

const PAGE_SIZE = 50; // backend maximum is 100

export default function HistoryPage() {
  const [rows, setRows] = useState<EvaluationSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    listEvaluations(PAGE_SIZE, controller.signal)
      .then(({ evaluations }) => setRows(evaluations))
      .catch((err) => {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : "Could not load evaluations.");
      });
    return () => controller.abort();
  }, []);

  return (
    <div>
      <h1 className="page-title">Evaluation history</h1>
      <p className="page-description">The {PAGE_SIZE} most recent evaluations.</p>

      {error && (
        <p role="alert" className="note note-error mt-8">
          <ErrorIcon className="note-icon text-red-900" />
          <span>{error}</span>
        </p>
      )}
      {!error && rows === null && (
        <p className="mt-8 flex items-center gap-2 text-sm text-gray-900">
          <Spinner />
          Loading…
        </p>
      )}
      {rows && rows.length === 0 && (
        <div className="mt-8 rounded-lg border border-dashed border-gray-500 px-6 py-14 text-center">
          <p className="text-sm font-medium text-gray-1000">No evaluations yet.</p>
          <p className="mt-1 text-sm text-gray-900">Finished evaluations appear here with their saved reports.</p>
          <Link to="/" className="btn-primary mt-5">
            Evaluate a vendor
          </Link>
        </div>
      )}
      {rows && rows.length > 0 && (
        <div className="mt-8 overflow-x-auto rounded-lg border border-gray-400 bg-background-100 shadow-surface">
          <table className="w-full text-sm">
            <thead className="table-head">
              <tr>
                <th className="px-4 py-2.5 font-medium">Vendor</th>
                <th className="px-4 py-2.5 font-medium">Evaluated for</th>
                <th className="px-4 py-2.5 font-medium">Recommendation</th>
                <th className="px-4 py-2.5 text-right font-medium">Composite</th>
                <th className="px-4 py-2.5 text-right font-medium">Confidence</th>
                <th className="px-4 py-2.5 font-medium">Date</th>
                <th className="px-4 py-2.5">
                  <span className="sr-only">Report</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-300">
              {rows.map((row) => (
                <tr key={row.evaluation_id} className="transition-colors hover:bg-background-200">
                  <td className="px-4 py-3 font-medium text-gray-1000">{row.vendor_name}</td>
                  <td className="px-4 py-3 text-gray-900">{row.company_name}</td>
                  <td className="px-4 py-3">
                    <RecommendationBadge value={row.recommendation} size="sm" />
                  </td>
                  <td className="px-4 py-3 text-right font-medium tabular-nums">{formatScore(row.scores.composite)}</td>
                  <td className="px-4 py-3 text-right tabular-nums">{formatPercent(row.confidence)}</td>
                  <td className="whitespace-nowrap px-4 py-3 text-gray-900">{formatDate(row.created_at)}</td>
                  <td className="px-4 py-3 text-right">
                    <Link
                      to={`/evaluations/${row.evaluation_id}/report`}
                      className="btn-secondary btn-sm"
                      aria-label={`Report for ${row.vendor_name}`}
                    >
                      Report
                    </Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
