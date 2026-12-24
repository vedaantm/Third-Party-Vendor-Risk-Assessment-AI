import { useEffect, useState } from "react";
import { ApiError, getDecisions, postDecision } from "../api/client";
import type { DecisionChoice, DecisionOutcome, DecisionState } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { formatDate } from "../lib/format";
import { WarningIcon } from "./Icons";

/**
 * Approve or reject an evaluation (ADR 0014). The API enforces the rules;
 * this only explains them and asks for a fresh sign-in when needed.
 *
 * A decision needs a sign-in from the last few minutes (the API allows
 * STEP_UP_MAX_AGE_SECONDS, 300 by default). An older one sends the user to
 * Keycloak first. The choice and reason are kept in sessionStorage across
 * that trip, and the user confirms again on return: nothing is sent on
 * their behalf without a click after they signed in.
 */

/** A little under the API's 300 s, so a slow click doesn't hit the 401. */
export const STEP_UP_WINDOW_S = 270;
const RECORDED = "Your decision is recorded.";
export const DRAFT_KEY = "vendoriq.decisionDraft";

interface Draft {
  evaluationId: string;
  decision: DecisionChoice;
  reason: string;
}

function readDraft(evaluationId: string): Draft | null {
  try {
    const draft = JSON.parse(sessionStorage.getItem(DRAFT_KEY) ?? "null") as Draft | null;
    if (draft?.evaluationId !== evaluationId) return null;
    if (draft.decision !== "approve" && draft.decision !== "reject") return null;
    return { evaluationId, decision: draft.decision, reason: typeof draft.reason === "string" ? draft.reason : "" };
  } catch {
    return null;
  }
}

const OUTCOME_LABEL: Record<DecisionOutcome, string> = {
  pending: "Awaiting a decision",
  awaiting_second_approval: "Awaiting a second approval",
  approved: "Approved",
  rejected: "Rejected",
};

const OUTCOME_BADGE: Record<DecisionOutcome, string> = {
  pending: "badge-gray",
  awaiting_second_approval: "badge-amber",
  approved: "badge-green",
  rejected: "badge-red",
};

export default function DecisionPanel({ evaluationId }: { evaluationId: string }) {
  const auth = useAuth();
  const [state, setState] = useState<DecisionState | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  // Taken once: a draft from before a step-up redirect
  const [draft] = useState(() => readDraft(evaluationId));
  const [choice, setChoice] = useState<DecisionChoice | null>(draft?.decision ?? null);
  const [reason, setReason] = useState(draft?.reason ?? "");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    sessionStorage.removeItem(DRAFT_KEY);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    getDecisions(evaluationId, controller.signal)
      .then(setState)
      .catch((err) => {
        if (controller.signal.aborted) return;
        setLoadError(err instanceof Error ? err.message : "Could not load decisions.");
      });
    return () => controller.abort();
  }, [evaluationId]);

  if (loadError) {
    return (
      <section className="card" aria-label="Decision">
        <h2 className="section-title">Decision</h2>
        <p className="field-error">{loadError}</p>
      </section>
    );
  }
  if (!state) return null;

  const you = state.you;
  const overriding = state.required_approvals > 1;
  const reasonNeeded = choice === "approve" && (you?.reason_required ?? overriding);
  const final = state.outcome === "approved" || state.outcome === "rejected";

  function stepUp(decision: DecisionChoice) {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ evaluationId, decision, reason } satisfies Draft));
    auth?.stepUp(`${window.location.pathname}${window.location.search}`);
  }

  async function submit() {
    if (!choice) return;
    setError(null);
    if (reasonNeeded && !reason.trim()) {
      setError("Give a reason for approving over the AI's REJECT.");
      return;
    }
    const now = Date.now() / 1000;
    if (auth && (auth.authTime == null || now - auth.authTime > STEP_UP_WINDOW_S)) {
      stepUp(choice);
      return;
    }
    setSubmitting(true);
    try {
      const next = await postDecision(evaluationId, { decision: choice, reason: reason.trim() || null });
      setState({ ...next, you: { can_decide: false, why_not: RECORDED, reason_required: overriding } });
      setChoice(null);
      setReason("");
    } catch (err) {
      if (err instanceof ApiError && err.stepUp) {
        stepUp(choice);
        return;
      }
      setError(err instanceof Error ? err.message : "Could not record the decision.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="card" aria-label="Decision">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="section-title">Decision</h2>
          <p className="section-description">The AI recommends; a person decides. Every decision is recorded.</p>
        </div>
        <p className={`badge h-6 px-2.5 text-13 ${OUTCOME_BADGE[state.outcome]}`} data-testid="decision-outcome">
          {OUTCOME_LABEL[state.outcome]}
        </p>
      </div>
      {overriding && !final && (
        <p className="note note-warning mt-4">
          <WarningIcon className="note-icon text-amber-900" />
          <span>The AI recommended REJECT. Approving needs two approvers, each giving a reason.</span>
        </p>
      )}

      {state.decisions.length > 0 && (
        <ul className="mt-4 space-y-2 text-sm">
          {state.decisions.map((d) => (
            <li key={`${d.decided_by}-${d.created_at}`} className="rounded-md border border-gray-400 bg-background-200 px-3 py-2.5">
              <span className="font-medium">{d.decision === "approve" ? "Approved" : "Rejected"}</span>
              {" by "}
              {d.decided_by_name ?? "an approver"} <span className="text-gray-900">· {formatDate(d.created_at)}</span>
              {d.reason && <p className="mt-1 text-gray-1000">{d.reason}</p>}
            </li>
          ))}
        </ul>
      )}

      {you && !you.can_decide && you.why_not && (!final || you.why_not === RECORDED) && (
        <p className="mt-4 text-sm text-gray-900">{you.why_not}</p>
      )}

      {you?.can_decide && (
        <div className="mt-5 space-y-4 border-t border-gray-300 pt-5">
          {draft && (
            <p role="status" className="note note-neutral">
              You signed in again. Confirm your decision to record it.
            </p>
          )}
          <fieldset className="grid gap-2 text-sm sm:grid-cols-2">
            <legend className="label">Your decision</legend>
            {(["approve", "reject"] as const).map((value) => (
              <label
                key={value}
                className={`flex cursor-pointer items-center gap-2.5 rounded-md border px-3 py-2.5 font-medium transition-colors ${
                  choice === value ? "border-gray-1000 bg-gray-100" : "border-gray-400 hover:border-gray-500 hover:bg-background-200"
                }`}
              >
                <input
                  className="h-4 w-4 accent-gray-1000"
                  type="radio"
                  name="decision"
                  value={value}
                  checked={choice === value}
                  onChange={() => setChoice(value)}
                />
                {value === "approve" ? "Approve" : "Reject"}
              </label>
            ))}
          </fieldset>
          <label className="block">
            <span className="label">Reason{reasonNeeded ? " (required)" : " (optional)"}</span>
            <textarea
              className="input"
              rows={3}
              maxLength={4000}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </label>
          {error && (
            <p role="alert" className="field-error">
              {error}
            </p>
          )}
          <button
            type="button"
            className="btn-primary"
            disabled={!choice || submitting}
            onClick={() => void submit()}
          >
            {draft ? "Confirm decision" : "Record decision"}
          </button>
        </div>
      )}
    </section>
  );
}
