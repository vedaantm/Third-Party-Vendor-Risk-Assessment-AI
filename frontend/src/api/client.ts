import type {
  CompanySearchResult,
  DecisionChoice,
  DecisionState,
  EvaluateAccepted,
  EvaluateRequest,
  EvaluationReport,
  EvaluationSummary,
  Job,
  ValidationErrorItem,
} from "./types";

export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "");
const API = `${API_BASE_URL}/api/v1`;

/**
 * A non-2xx response. `validation` is set for 422s. `stepUp` is set when the
 * API wants a fresh sign-in for this action (RFC 9470), not a new token.
 */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly validation: ValidationErrorItem[] = [],
    readonly stepUp = false,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/**
 * Sign-in hooks, set by AuthProvider (src/auth): where the access token
 * comes from, and what to do when the API says it is no longer valid.
 */
type TokenSource = () => Promise<string | null>;
let accessToken: TokenSource = async () => null;
let onUnauthorized: () => void = () => {};

export function setAuthHooks(hooks: { accessToken: TokenSource; onUnauthorized: () => void }) {
  accessToken = hooks.accessToken;
  onUnauthorized = hooks.onUnauthorized;
}

/** A 401 that asks the user to sign in again, rather than saying the token is bad. */
export function isStepUpChallenge(response: Response): boolean {
  return (
    response.status === 401 &&
    (response.headers.get("WWW-Authenticate") ?? "").includes('error="insufficient_user_authentication"')
  );
}

/** The vendor portal authenticates with its invite (ADR 0005), never with a user's token. */
export function isPortalPath(path: string): boolean {
  return path === "/portal" || path.startsWith("/portal/") || path.startsWith("/portal?");
}

async function authHeader(path: string): Promise<Record<string, string>> {
  if (isPortalPath(path)) return {};
  const token = await accessToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API}${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...(await authHeader(path)),
      },
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, `Could not reach the VendorIQ API at ${API_BASE_URL}.`);
  }

  if (response.ok) return (await response.json()) as T;
  // A step-up is the caller's to handle: the token is fine, the sign-in is old
  const stepUp = isStepUpChallenge(response);
  if (response.status === 401 && !stepUp && !isPortalPath(path)) onUnauthorized();

  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    /* non-JSON error body */
  }
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (response.status === 422 && Array.isArray(detail)) {
    throw new ApiError(422, "Some fields are invalid.", detail as ValidationErrorItem[]);
  }
  // Structured details (e.g. 409 company_choice_required) carry a message
  const structured = (detail as { message?: unknown } | null | undefined)?.message;
  const message =
    typeof detail === "string"
      ? detail
      : typeof structured === "string"
        ? structured
        : `Request failed (${response.status}).`;
  throw new ApiError(response.status, message, [], stepUp);
}

export function searchCompanies(q: string, signal?: AbortSignal) {
  return request<CompanySearchResult>(`/companies/search?q=${encodeURIComponent(q)}`, { signal });
}

export function submitEvaluation(body: EvaluateRequest) {
  return request<EvaluateAccepted>("/evaluate", { method: "POST", body: JSON.stringify(body) });
}

export function getJob(jobId: string, signal?: AbortSignal) {
  return request<Job>(`/jobs/${encodeURIComponent(jobId)}`, { signal });
}

/** The backend caps limit at 100. */
export function listEvaluations(limit = 50, signal?: AbortSignal) {
  return request<{ evaluations: EvaluationSummary[] }>(`/evaluations?limit=${limit}`, { signal });
}

export function getReport(evaluationId: string, signal?: AbortSignal) {
  return request<EvaluationReport>(`/evaluations/${encodeURIComponent(evaluationId)}/report`, { signal });
}

export function getDecisions(evaluationId: string, signal?: AbortSignal) {
  return request<DecisionState>(`/evaluations/${encodeURIComponent(evaluationId)}/decisions`, { signal });
}

export function postDecision(evaluationId: string, body: { decision: DecisionChoice; reason: string | null }) {
  return request<DecisionState>(`/evaluations/${encodeURIComponent(evaluationId)}/decisions`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}
