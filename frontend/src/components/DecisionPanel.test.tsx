import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { DecisionState } from "../api/types";
import { AuthContext, type Auth } from "../auth/AuthProvider";
import { json, mockFetch, on } from "../test/fetchMock";
import DecisionPanel, { DRAFT_KEY, STEP_UP_WINDOW_S } from "./DecisionPanel";

const PATH = "/api/v1/evaluations/eval-1/decisions";

function state(overrides: Partial<DecisionState> = {}): DecisionState {
  return {
    evaluation_id: "eval-1",
    ai_recommendation: "REVIEW",
    required_approvals: 1,
    outcome: "pending",
    decisions: [],
    you: { can_decide: true, why_not: null, reason_required: false },
    ...overrides,
  };
}

function signedIn(secondsAgo: number | null = 10): Auth {
  return {
    name: "Ada Approver",
    authTime: secondsAgo == null ? null : Math.floor(Date.now() / 1000) - secondsAgo,
    stepUp: vi.fn(),
    signOut: vi.fn(),
  };
}

function renderPanel(auth: Auth | null = signedIn()) {
  return render(
    <AuthContext.Provider value={auth}>
      <DecisionPanel evaluationId="eval-1" />
    </AuthContext.Provider>,
  );
}

function posted(fetch: ReturnType<typeof mockFetch>) {
  return fetch.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "POST")
    .map(([, init]) => JSON.parse((init as RequestInit).body as string));
}

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

test("shows the outcome and the decisions so far", async () => {
  mockFetch(
    on("GET", PATH, () =>
      json(200, state({
        ai_recommendation: "REJECT",
        required_approvals: 2,
        outcome: "awaiting_second_approval",
        decisions: [{ decision: "approve", decided_by: "u2", decided_by_name: "Bea Approver",
          reason: "Contract caps the exposure", created_at: "2026-12-01T10:00:00+00:00" }],
      }))),
  );
  renderPanel();
  expect(await screen.findByTestId("decision-outcome")).toHaveTextContent("Awaiting a second approval");
  expect(screen.getByText(/Bea Approver/)).toBeInTheDocument();
  expect(screen.getByText("Contract caps the exposure")).toBeInTheDocument();
  expect(screen.getByText(/Approving needs two approvers/)).toBeInTheDocument();
});

test("explains why the user can't decide, and offers no buttons", async () => {
  mockFetch(on("GET", PATH, () =>
    json(200, state({ you: { can_decide: false, why_not: "You ran this evaluation, so someone else must decide on it.", reason_required: false } }))));
  renderPanel();
  expect(await screen.findByText(/You ran this evaluation/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /decision/i })).not.toBeInTheDocument();
});

test("a recent sign-in records the decision straight away", async () => {
  const fetch = mockFetch(
    on("GET", PATH, () => json(200, state())),
    on("POST", PATH, () => json(201, state({ outcome: "approved", you: undefined,
      decisions: [{ decision: "approve", decided_by: "u1", decided_by_name: "Ada Approver", reason: null,
        created_at: "2026-12-01T10:00:00+00:00" }] }))),
  );
  const auth = signedIn();
  renderPanel(auth);
  await userEvent.click(await screen.findByLabelText("Approve"));
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  expect(await screen.findByTestId("decision-outcome")).toHaveTextContent("Approved");
  expect(posted(fetch)).toEqual([{ decision: "approve", reason: null }]);
  expect(auth.stepUp).not.toHaveBeenCalled();
  expect(screen.getByText("Your decision is recorded.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Record decision" })).not.toBeInTheDocument();
});

test("approving over an AI REJECT needs a reason before anything is sent", async () => {
  const fetch = mockFetch(on("GET", PATH, () =>
    json(200, state({ ai_recommendation: "REJECT", required_approvals: 2,
      you: { can_decide: true, why_not: null, reason_required: true } }))));
  renderPanel();
  await userEvent.click(await screen.findByLabelText("Approve"));
  expect(screen.getByText("Reason (required)")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  expect(screen.getByRole("alert")).toHaveTextContent("Give a reason");
  expect(posted(fetch)).toEqual([]);
});

test("rejecting an AI REJECT needs no reason", async () => {
  const fetch = mockFetch(
    on("GET", PATH, () => json(200, state({ ai_recommendation: "REJECT", required_approvals: 2,
      you: { can_decide: true, why_not: null, reason_required: true } }))),
    on("POST", PATH, () => json(201, state({ outcome: "rejected" }))),
  );
  renderPanel();
  await userEvent.click(await screen.findByLabelText("Reject"));
  expect(screen.getByText("Reason (optional)")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  expect(await screen.findByTestId("decision-outcome")).toHaveTextContent("Rejected");
  expect(posted(fetch)).toEqual([{ decision: "reject", reason: null }]);
});

test.each([
  ["too long ago", STEP_UP_WINDOW_S + 5],
  ["unknown", null],
])("a sign-in %s keeps the draft and signs in again, sending nothing", async (_label, secondsAgo) => {
  const fetch = mockFetch(on("GET", PATH, () => json(200, state())));
  const auth = signedIn(secondsAgo);
  renderPanel(auth);
  await userEvent.click(await screen.findByLabelText("Reject"));
  await userEvent.type(screen.getByRole("textbox"), "Unresolved SOC 2 exceptions");
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  expect(auth.stepUp).toHaveBeenCalledTimes(1);
  expect(posted(fetch)).toEqual([]);
  expect(JSON.parse(sessionStorage.getItem(DRAFT_KEY)!)).toEqual({
    evaluationId: "eval-1", decision: "reject", reason: "Unresolved SOC 2 exceptions" });
});

test("the API asking for a step-up also signs in again", async () => {
  mockFetch(
    on("GET", PATH, () => json(200, state())),
    on("POST", PATH, () => new Response(JSON.stringify({ detail: "Sign in again to record a decision." }), {
      status: 401,
      headers: { "Content-Type": "application/json",
        "WWW-Authenticate": 'Bearer error="insufficient_user_authentication", max_age="300"' },
    })),
  );
  const auth = signedIn();
  renderPanel(auth);
  await userEvent.click(await screen.findByLabelText("Approve"));
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  await waitFor(() => expect(auth.stepUp).toHaveBeenCalledTimes(1));
  expect(JSON.parse(sessionStorage.getItem(DRAFT_KEY)!)).toMatchObject({ decision: "approve" });
});

test("back from signing in, the draft is filled in but waits for a click", async () => {
  sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ evaluationId: "eval-1", decision: "reject", reason: "Too risky" }));
  const fetch = mockFetch(
    on("GET", PATH, () => json(200, state())),
    on("POST", PATH, () => json(201, state({ outcome: "rejected" }))),
  );
  renderPanel();
  expect(await screen.findByText(/You signed in again/)).toBeInTheDocument();
  expect(screen.getByLabelText("Reject")).toBeChecked();
  expect(screen.getByRole("textbox")).toHaveValue("Too risky");
  expect(sessionStorage.getItem(DRAFT_KEY)).toBeNull(); // used once
  expect(posted(fetch)).toEqual([]);
  await userEvent.click(screen.getByRole("button", { name: "Confirm decision" }));
  expect(await screen.findByTestId("decision-outcome")).toHaveTextContent("Rejected");
  expect(posted(fetch)).toEqual([{ decision: "reject", reason: "Too risky" }]);
});

test("a draft for another evaluation is ignored", async () => {
  sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ evaluationId: "eval-2", decision: "approve", reason: "x" }));
  mockFetch(on("GET", PATH, () => json(200, state())));
  renderPanel();
  expect(await screen.findByLabelText("Approve")).not.toBeChecked();
  expect(screen.queryByText(/You signed in again/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Record decision" })).toBeDisabled();
});

test("a refusal from the API is shown", async () => {
  mockFetch(
    on("GET", PATH, () => json(200, state())),
    on("POST", PATH, () => json(409, { detail: "This evaluation's decision is final." })),
  );
  renderPanel();
  await userEvent.click(await screen.findByLabelText("Approve"));
  await userEvent.click(screen.getByRole("button", { name: "Record decision" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("decision is final");
});
