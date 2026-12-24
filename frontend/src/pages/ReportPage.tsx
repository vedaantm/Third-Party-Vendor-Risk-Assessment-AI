import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiError, getReport } from "../api/client";
import { AGENT_KEYS, type AgentKey, type EvaluationReport } from "../api/types";
import AgentEvidence from "../components/AgentEvidence";
import AgentWarnings from "../components/AgentWarnings";
import DecisionPanel from "../components/DecisionPanel";
import { ArrowLeftIcon, ErrorIcon, Spinner } from "../components/Icons";
import OfacBanner from "../components/OfacBanner";
import RecommendationBadge from "../components/RecommendationBadge";
import RedFlagList from "../components/RedFlagList";
import ScoreSummary from "../components/ScoreSummary";
import { AGENT_LABELS, notRunAgents, truncatedAgentsFromRedFlags } from "../lib/agents";
import { formatDate } from "../lib/format";

/** The report endpoint doesn't return the OFAC result or truncated_agents — the evaluations table doesn't store them. */
const OFAC_NOT_STORED =
  "Saved reports don't include the OFAC screening result. Check the original evaluation, or screen this vendor manually.";

function agentScores(report: EvaluationReport): Record<AgentKey, number | null> {
  return Object.fromEntries(
    AGENT_KEYS.map((k) => {
      const entry = report.agent_breakdown[k];
      return [k, entry && !("status" in entry) ? entry.score : null];
    }),
  ) as Record<AgentKey, number | null>;
}

export default function ReportPage() {
  const { evaluationId } = useParams<{ evaluationId: string }>();
  const [report, setReport] = useState<EvaluationReport | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!evaluationId) return;
    const controller = new AbortController();
    getReport(evaluationId, controller.signal)
      .then(setReport)
      .catch((err) => {
        if (controller.signal.aborted) return;
        setError(err instanceof ApiError && err.status === 404 ? "Evaluation not found." : err instanceof Error ? err.message : "Could not load the report.");
      });
    return () => controller.abort();
  }, [evaluationId]);

  if (error) {
    return (
      <div role="alert" className="note note-error mx-auto max-w-2xl p-5">
        <ErrorIcon className="note-icon text-red-900" />
        <div className="min-w-0">
          <p className="font-semibold">{error}</p>
          <Link to="/history" className="btn-secondary btn-sm mt-4">Back to history</Link>
        </div>
      </div>
    );
  }
  if (!report)
    return (
      <p className="flex items-center gap-2 text-sm text-gray-900">
        <Spinner />
        Loading report…
      </p>
    );

  const weights = report.weights_used ?? {};

  return (
    <div className="space-y-6">
      <Link to="/history" className="btn-tertiary btn-sm -ml-3" aria-label="Back to History">
        <ArrowLeftIcon />
        History
      </Link>

      <div className="flex flex-wrap items-start justify-between gap-6 border-b border-gray-400 pb-6">
        <div className="min-w-0">
          <p className="font-mono text-xs text-gray-900">Saved report · {report.evaluation_id}</p>
          <h1 className="page-title mt-2">{report.vendor_name}</h1>
          <p className="mt-1 text-sm text-gray-900">
            Evaluated for {report.evaluated_for} · {formatDate(report.created_at)}
          </p>
        </div>
        <RecommendationBadge value={report.recommendation} />
      </div>

      <OfacBanner status={null} missingNote={OFAC_NOT_STORED} />
      <AgentWarnings unavailable={notRunAgents(report.agent_breakdown)} truncated={truncatedAgentsFromRedFlags(report.red_flags)} />

      <DecisionPanel evaluationId={report.evaluation_id} />

      <ScoreSummary
        composite={report.scores.composite}
        fit={report.scores.fit}
        confidence={report.scores.confidence}
        agentScores={agentScores(report)}
      />

      <div className="grid items-start gap-6 lg:grid-cols-2">
        <RedFlagList flags={report.red_flags} />
        <div className="card">
          <h2 className="section-title">Weights used</h2>
          <dl className="mt-3 divide-y divide-gray-300 text-sm">
            {AGENT_KEYS.map((k) => (
              <div key={k} className="flex justify-between py-2">
                <dt className="text-gray-900">{AGENT_LABELS[k]}</dt>
                <dd className="font-medium tabular-nums text-gray-1000">{weights[k] != null ? weights[k]!.toFixed(2) : "—"}</dd>
              </div>
            ))}
          </dl>
        </div>
      </div>

      <AgentEvidence breakdown={report.agent_breakdown} />

      {report.full_explanation && (
        <details className="card">
          <summary className="cursor-pointer section-title">Full summary for the CPO</summary>
          <pre className="mt-4 whitespace-pre-wrap font-sans text-sm leading-6 text-gray-1000">{report.full_explanation}</pre>
        </details>
      )}
    </div>
  );
}
