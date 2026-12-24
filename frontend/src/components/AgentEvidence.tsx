import { AGENT_KEYS, type AgentBreakdownEntry, type AgentKey } from "../api/types";
import { AGENT_LABELS } from "../lib/agents";
import { formatPercent, formatScore } from "../lib/format";

interface Props {
  breakdown: Record<AgentKey, AgentBreakdownEntry> | null | undefined;
  certEvidence?: string[] | null;
  /** Shown instead of the per-agent section, e.g. while the report loads. */
  breakdownNote?: string | null;
}

function EvidenceItems({ items }: { items: string[] }) {
  if (items.length === 0) return <p className="text-sm text-gray-900">No evidence cited.</p>;
  return (
    <ul className="list-disc space-y-1 pl-5 text-sm leading-6 text-gray-1000 marker:text-gray-700">
      {items.map((e, i) => (
        <li key={`${i}-${e}`}>{e}</li>
      ))}
    </ul>
  );
}

export default function AgentEvidence({ breakdown, certEvidence, breakdownNote }: Props) {
  return (
    <div className="card">
      <h2 className="section-title">Evidence</h2>
      <p className="section-description">What each analysis cited, so every score can be checked.</p>
      <div className="mt-4 divide-y divide-gray-300">

      {certEvidence && certEvidence.length > 0 && (
        <div className="py-4 first:pt-0">
          <h3 className="mb-1.5 text-sm font-semibold text-gray-1000">Certification discovery</h3>
          <EvidenceItems items={certEvidence} />
        </div>
      )}

      {breakdownNote ? (
        <p className="py-4 text-sm text-gray-900 first:pt-0">{breakdownNote}</p>
      ) : (
        breakdown &&
        AGENT_KEYS.map((key) => {
          const entry = breakdown[key];
          if (!entry || "status" in entry) {
            return (
              <div key={key} className="py-4 first:pt-0 last:pb-0">
                <h3 className="text-sm font-semibold text-gray-1000">{AGENT_LABELS[key]}</h3>
                <p className="mt-0.5 text-sm text-amber-900">Not run — no result from this analysis.</p>
              </div>
            );
          }
          return (
            <div key={key} className="py-4 first:pt-0 last:pb-0">
              <h3 className="flex flex-wrap items-baseline gap-x-2 text-sm font-semibold text-gray-1000">
                {AGENT_LABELS[key]}
                <span className="text-13 font-normal tabular-nums text-gray-900">
                  {formatScore(entry.score)} · confidence {formatPercent(entry.confidence)}
                </span>
              </h3>
              {entry.explanation && <p className="mb-2 mt-1 text-sm leading-6 text-gray-900">{entry.explanation}</p>}
              <EvidenceItems items={entry.evidence ?? []} />
              {entry.reasoning && (
                <details className="mt-2 text-sm">
                  <summary className="w-fit cursor-pointer rounded-md font-medium text-gray-900 hover:text-gray-1000">Analyst reasoning</summary>
                  <p className="mt-2 whitespace-pre-wrap rounded-md border border-gray-400 bg-background-200 p-3 leading-6 text-gray-1000">{entry.reasoning}</p>
                </details>
              )}
            </div>
          );
        })
      )}
      </div>
    </div>
  );
}
