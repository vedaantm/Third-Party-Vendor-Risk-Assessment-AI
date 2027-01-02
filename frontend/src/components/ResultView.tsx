import { Link } from "react-router-dom";
import type { EvaluationReport, EvaluationResult, VendorIdentity } from "../api/types";
import { truncatedAgentsFromRedFlags } from "../lib/agents";
import AgentEvidence from "./AgentEvidence";
import AgentWarnings from "./AgentWarnings";
import CertificationTiers from "./CertificationTiers";
import InjectionBanner from "./InjectionBanner";
import OfacBanner from "./OfacBanner";
import RecommendationBadge from "./RecommendationBadge";
import RedFlagList from "./RedFlagList";
import ScoreSummary from "./ScoreSummary";

const DEALBREAKER_TEXT: Record<string, string> = {
  clear: "No dealbreakers triggered.",
  needs_review: "A dealbreaker is only self-reported by the vendor — needs review.",
  hard_reject: "A dealbreaker was triggered with no evidence clearing it.",
};

/** "Evaluated as …": which company the data was read for (ADR 0024). */
export function evaluatedAs(v: VendorIdentity): string {
  if (v.kind === "listed") {
    const listing = v.exchange && v.ticker ? `${v.exchange}: ${v.ticker}` : "listed";
    return [`Evaluated as ${v.names[0] ?? v.name}`, listing, v.country].filter(Boolean).join(" · ");
  }
  if (v.kind === "registered")
    return [`Evaluated as ${v.names[0] ?? v.name}`, "registered company, not listed", v.country, v.lei && `LEI ${v.lei}`]
      .filter(Boolean)
      .join(" · ");
  return "Evaluated as a company that is not listed: no stock-market or SEC data was used";
}

interface Props {
  result: EvaluationResult;
  report: EvaluationReport | null;
  reportError: string | null;
}

export default function ResultView({ result, report, reportError }: Props) {
  // Older stored results predate the field; only they fall back to red flags
  const truncated = result.truncated_agents ?? truncatedAgentsFromRedFlags(result.red_flags);
  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-6 border-b border-gray-400 pb-6">
        <div className="min-w-0">
          <p className="font-mono text-xs text-gray-900">Evaluation {result.evaluation_id}</p>
          <h1 className="page-title mt-2">{result.vendor_name}</h1>
          {result.industry && <p className="mt-1 text-sm text-gray-900">{result.industry}</p>}
          {result.vendor_identity && (
            <p className="mt-1 text-sm text-gray-900" data-testid="evaluated-as">
              {evaluatedAs(result.vendor_identity)}
              {result.vendor_identity.domain && ` · ${result.vendor_identity.domain}`}
            </p>
          )}
        </div>
        <div className="flex flex-col items-start gap-2 sm:items-end">
          <RecommendationBadge value={result.recommendation} />
          {result.dealbreaker_status && (
            <p className="max-w-xs text-13 text-gray-900 sm:text-right">{DEALBREAKER_TEXT[result.dealbreaker_status] ?? result.dealbreaker_status}</p>
          )}
        </div>
      </div>

      <OfacBanner status={result.ofac_status} matches={result.ofac_matches} />
      <InjectionBanner check={result.injection_check} />
      <AgentWarnings
        unavailable={result.unavailable_agents ?? []}
        truncated={truncated}
        fallback={result.fallback_agents ?? []}
        errors={result.agent_errors ?? {}}
      />

      <ScoreSummary
        composite={result.composite_score}
        fit={result.fit_score}
        confidence={result.confidence}
        agentScores={result.agent_scores}
      />

      <div className="grid items-start gap-6 lg:grid-cols-2">
        <RedFlagList flags={result.red_flags} />
        <CertificationTiers tiers={result.certification_evidence_tiers} regulations={result.regulatory_frameworks_disclosed} />
      </div>

      <AgentEvidence
        breakdown={report?.agent_breakdown}
        certEvidence={result.cert_evidence}
        breakdownNote={reportError ?? (report ? null : "Loading each analysis's evidence…")}
      />

      {result.final_explanation && (
        <details className="card">
          <summary className="cursor-pointer section-title">Full summary for the CPO</summary>
          <pre className="mt-4 whitespace-pre-wrap font-sans text-sm leading-6 text-gray-1000">{result.final_explanation}</pre>
        </details>
      )}

      <div className="flex flex-wrap gap-3 border-t border-gray-400 pt-6">
        <Link to="/" className="btn-secondary">New evaluation</Link>
        <Link to={`/evaluations/${result.evaluation_id}/report`} className="btn-secondary">Saved report</Link>
      </div>
    </div>
  );
}
