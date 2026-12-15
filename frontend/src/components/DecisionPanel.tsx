import { useEffect, useState } from "react";
import { ApiError, getDecisions, postDecision } from "../api/client";
import type { DecisionChoice, DecisionOutcome, DecisionState } from "../api/types";
import { useAuth } from "../auth/AuthProvider";
import { formatDate } from "../lib/format";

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
        <p className="mt-2 text-sm text-red-700">{loadError}</p>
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
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="section-title">Decision</h2>
        <p className="text-sm font-medium text-slate-900" data-testid="decision-outcome">
          {OUTCOME_LABEL[state.outcome]}
        </p>
      </div>
      {overriding && !final && (
        <p className="mt-2 text-sm text-amber-800">
          The AI recommended REJECT. Approving needs two approvers, each giving a reason.
        </p>
      )}

      {state.decisions.length > 0 && (
        <ul className="mt-3 space-y-2 text-sm">
          {state.decisions.map((d) => (
            <li key={`${d.decided_by}-${d.created_at}`} className="rounded-md bg-slate-50 px-3 py-2">
              <span className="font-medium">{d.decision === "approve" ? "Approved" : "Rejected"}</span>
              {" by "}
              {d.decided_by_name ?? "an approver"} · {formatDate(d.created_at)}
              {d.reason && <p className="mt-1 text-slate-700">{d.reason}</p>}
            </li>
          ))}
        </ul>
      )}

      {you && !you.can_decide && you.why_not && (!final || you.why_not === RECORDED) && (
        <p className="mt-3 text-sm text-slate-600">{you.why_not}</p>
      )}

      {you?.can_decide && (
        <div className="mt-4 space-y-3">
          {draft && (
            <p role="status" className="text-sm text-slate-700">
              You signed in again. Confirm your decision to record it.
            </p>
          )}
          <fieldset className="flex gap-4 text-sm">
            <legend className="sr-only">Your decision</legend>
            {(["approve", "reject"] as const).map((value) => (
              <label key={value} className="flex items-center gap-2">
                <input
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
          <label className="block text-sm">
            <span className="text-slate-700">Reason{reasonNeeded ? " (required)" : " (optional)"}</span>
            <textarea
              className="mt-1 w-full rounded-md border border-slate-300 p-2"
              rows={3}
              maxLength={4000}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </label>
          {error && (
            <p role="alert" className="text-sm text-red-700">
              {error}
            </p>
          )}
          <button
            type="button"
            className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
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
