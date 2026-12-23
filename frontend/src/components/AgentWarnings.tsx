import { agentLabel } from "../lib/agents";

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

/** Visible warnings for incomplete or less reliable analyses — each forces human review. */
export default function AgentWarnings({ unavailable, truncated, fallback = [], errors = {} }: Props) {
  if (unavailable.length === 0 && truncated.length === 0 && fallback.length === 0) return null;
  const reasons = unavailable.filter((agent) => errors[agent]);
  return (
    <div className="space-y-3">
      {unavailable.length > 0 && (
        <div role="alert" data-testid="unavailable-agents" className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-amber-900">
          <h2 className="text-sm font-semibold">
            {unavailable.length === 1 ? "1 analysis" : `${unavailable.length} analyses`} did not complete: {names(unavailable)}
          </h2>
          <p className="mt-1 text-sm">
            No usable result was produced, so its weight was spread across the other analyses. The evaluation is
            incomplete and needs human review.
          </p>
          {reasons.length > 0 && (
            <ul className="mt-2 list-disc pl-5 text-sm" data-testid="agent-errors">
              {reasons.map((agent) => (
                <li key={agent}>
                  {agentLabel(agent)}: {errors[agent]}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {truncated.length > 0 && (
        <div role="alert" data-testid="truncated-agents" className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-amber-900">
          <h2 className="text-sm font-semibold">
            Output cut off for: {names(truncated)}
          </h2>
          <p className="mt-1 text-sm">
            The score was recovered, but red flags and evidence after the cut-off may be missing. This evaluation
            needs human review.
          </p>
        </div>
      )}
      {fallback.length > 0 && (
        <div role="alert" data-testid="fallback-agents" className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-amber-900">
          <h2 className="text-sm font-semibold">Smaller fallback model used for: {names(fallback)}</h2>
          <p className="mt-1 text-sm">
            The main AI model's daily limit was reached. These scores are usable but less reliable, so this evaluation
            needs human review.
          </p>
        </div>
      )}
    </div>
  );
}
