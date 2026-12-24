import { agentLabel } from "../lib/agents";
import { WarningIcon } from "./Icons";

interface Props {
  unavailable: string[];
  truncated: string[];
  /** Agents that ran on the smaller fallback model (forces REVIEW). */
  fallback?: string[];
  /** Why each unavailable agent has no result, when the job recorded it. */
  errors?: Record<string, string>;
}

function names(agents: string[]) {
  return agents.map(agentLabel).join(", ");
}

function Warning({ testId, title, children }: { testId: string; title: string; children: React.ReactNode }) {
  return (
    <div role="alert" data-testid={testId} className="note note-warning">
      <WarningIcon className="note-icon text-amber-900" />
      <div className="min-w-0">
        <h2 className="font-semibold">{title}</h2>
        {children}
      </div>
    </div>
  );
}

/** Visible warnings for incomplete or less reliable analyses — each forces human review. */
export default function AgentWarnings({ unavailable, truncated, fallback = [], errors = {} }: Props) {
  if (unavailable.length === 0 && truncated.length === 0 && fallback.length === 0) return null;
  const reasons = unavailable.filter((agent) => errors[agent]);
  return (
    <div className="space-y-3">
      {unavailable.length > 0 && (
        <Warning
          testId="unavailable-agents"
          title={`${unavailable.length === 1 ? "1 analysis" : `${unavailable.length} analyses`} did not complete: ${names(unavailable)}`}
        >
          <p className="mt-1">
            No usable result was produced, so its weight was spread across the other analyses. The evaluation is
            incomplete and needs human review.
          </p>
          {reasons.length > 0 && (
            <ul className="mt-2 list-disc space-y-0.5 pl-5" data-testid="agent-errors">
              {reasons.map((agent) => (
                <li key={agent}>
                  {agentLabel(agent)}: {errors[agent]}
                </li>
              ))}
            </ul>
          )}
        </Warning>
      )}
      {truncated.length > 0 && (
        <Warning testId="truncated-agents" title={`Output cut off for: ${names(truncated)}`}>
          <p className="mt-1">
            The score was recovered, but red flags and evidence after the cut-off may be missing. This evaluation
            needs human review.
          </p>
        </Warning>
      )}
      {fallback.length > 0 && (
        <Warning testId="fallback-agents" title={`Smaller fallback model used for: ${names(fallback)}`}>
          <p className="mt-1">
            The main AI model's daily limit was reached. These scores are usable but less reliable, so this evaluation
            needs human review.
          </p>
        </Warning>
      )}
    </div>
  );
}
