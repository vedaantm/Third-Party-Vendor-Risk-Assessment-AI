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

async function send(path: string, init: RequestInit | undefined, accept: string): Promise<Response> {
  try {
    return await fetch(`${API}${path}`, {
      ...init,
      headers: {
        Accept: accept,
        ...(init?.body ? { "Content-Type": "application/json" } : {}),
        ...(init?.headers as Record<string, string> | undefined),
        ...(await authHeader(path)),
      },
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, `Could not reach the VendorIQ API at ${API_BASE_URL}.`);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await send(path, init, "application/json");
  if (response.ok) return (await response.json()) as T;
  throw await errorFrom(response, path);
}

/** The ApiError for a non-2xx response (and a sign-out on a plain 401). */
async function errorFrom(response: Response, path: string): Promise<ApiError> {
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
    return new ApiError(422, "Some fields are invalid.", detail as ValidationErrorItem[]);
  }
  // Structured details (e.g. 409 company_choice_required) carry a message
  const structured = (detail as { message?: unknown } | null | undefined)?.message;
  const message =
    typeof detail === "string"
      ? detail
      : typeof structured === "string"
        ? structured
        : `Request failed (${response.status}).`;
  return new ApiError(response.status, message, [], stepUp);
}

export function searchCompanies(q: string, signal?: AbortSignal) {
  return request<CompanySearchResult>(`/companies/search?q=${encodeURIComponent(q)}`, { signal });
}

/**
 * idempotencyKey: the same key for the same submission (a double click, a
 * retry) gets the first one's job back instead of a second evaluation.
 */
export function submitEvaluation(body: EvaluateRequest, idempotencyKey?: string) {
  return request<EvaluateAccepted>("/evaluate", {
    method: "POST",
    body: JSON.stringify(body),
    headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
  });
}

/** A random key for one form submission; works on plain http too (no randomUUID there). */
export function newIdempotencyKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function getJob(jobId: string, signal?: AbortSignal) {
  return request<Job>(`/jobs/${encodeURIComponent(jobId)}`, { signal });
}

/**
 * Follow GET /jobs/{id}/events (server-sent events), calling onJob with
 * each `job` event. Resolves when the server ends the stream (the job
 * finished, or the server asks for a reconnect); rejects like request()
 * on an error response, or when the connection drops.
 */
export async function streamJob(jobId: string, onJob: (job: Job) => void, signal: AbortSignal): Promise<void> {
  const path = `/jobs/${encodeURIComponent(jobId)}/events`;
  const response = await send(path, { signal }, "text/event-stream");
  if (!response.ok) throw await errorFrom(response, path);
  if (!response.body) throw new ApiError(0, "This browser can't read the progress stream.");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, "\n");
      let end: number;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        const job = parseEvent(block);
        if (job) onJob(job);
      }
    }
  } catch (err) {
    if (signal.aborted) throw err;
    throw new ApiError(0, "The connection to the progress stream dropped.");
  } finally {
    reader.releaseLock();
  }
}

/** A `job` event's data; null for comments, retry hints and other events. */
export function parseEvent(block: string): Job | null {
  let event = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (event !== "job" || data.length === 0) return null;
  return JSON.parse(data.join("\n")) as Job;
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
