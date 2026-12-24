import { AGENT_KEYS, type AgentKey } from "../api/types";
import { AGENT_LABELS } from "../lib/agents";
import { formatPercent, formatScore } from "../lib/format";

interface Props {
  composite: number | null | undefined;
  fit: number | null | undefined;
  confidence: number | null | undefined;
  agentScores: Partial<Record<AgentKey, number | null>>;
}

function Stat({ label, value, hint }: { label: string; value: string; hint: string }) {
  return (
    <div className="rounded-lg border border-gray-400 bg-background-100 p-5 shadow-surface">
      <dt className="text-13 font-medium text-gray-900">{label}</dt>
      <dd className="mt-2 text-3xl font-semibold tabular-nums tracking-tight text-gray-1000">{value}</dd>
      <p className="mt-1 text-13 text-gray-900">{hint}</p>
    </div>
  );
}

export default function ScoreSummary({ composite, fit, confidence, agentScores }: Props) {
  return (
    <div className="space-y-4">
      <dl className="grid gap-4 sm:grid-cols-3">
        <Stat label="Composite" value={formatScore(composite)} hint="Weighted across all analyses, out of 100" />
        <Stat label="Fit score" value={formatScore(fit)} hint="Strategic, operational and reputation, out of 100" />
        <Stat label="Confidence" value={formatPercent(confidence)} hint="Auto-approval requires 95%" />
      </dl>
      <div className="card">
        <h2 className="section-title">Analysis scores</h2>
        <p className="section-description">Each analysis scores the vendor out of 100.</p>
        <ul className="mt-5 space-y-4" aria-label="Agent scores">
          {AGENT_KEYS.map((key) => {
            const score = agentScores[key];
            const available = score != null && Number.isFinite(score);
            return (
              <li key={key} className="grid grid-cols-[7.5rem_1fr_3.5rem] items-center gap-4 text-sm sm:grid-cols-[9rem_1fr_3.5rem]">
                <span className="text-gray-1000">{AGENT_LABELS[key]}</span>
                <div className="h-1.5 overflow-hidden rounded-full bg-gray-200">
                  {available && (
                    <div
                      className="h-full rounded-full bg-gray-1000"
                      style={{ width: `${Math.max(0, Math.min(100, score))}%` }}
                    />
                  )}
                </div>
                <span className={`text-right font-medium tabular-nums ${available ? "text-gray-1000" : "text-amber-900"}`}>
                  {available ? formatScore(score) : "N/A"}
                </span>
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
