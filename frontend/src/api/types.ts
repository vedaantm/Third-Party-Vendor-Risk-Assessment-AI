// Types mirror the backend exactly — see backend/app/api/routes.py and
// backend/app/db/models.py. Fields the backend may send as null are typed
// as such; the UI must never treat a missing value as a "good" one.

export const AGENT_KEYS = ["financial", "compliance", "operational", "reputation", "strategic"] as const;
export type AgentKey = (typeof AGENT_KEYS)[number];

export type Weights = Record<AgentKey, number>;

export type Recommendation = "APPROVE" | "REVIEW" | "REJECT";

/** app/services/ofac_screening.py — null when absent (e.g. saved reports). */
export type OfacStatus = "clear" | "match" | "possible_match" | "unavailable";

export type EvidenceTier =
  | "VERIFIED_REGISTRY"
  | "CORROBORATED"
  | "SELF_REPORTED_UNVERIFIABLE"
  | "CONTRADICTED";

// ── POST /api/v1/evaluate ─────────────────────────────────

/** routes.ClientProfile — every field is required by the backend. */
export interface ClientProfile {
  company_name: string;
  industry: string;
  contract_value: number;
  contract_years: number;
  risk_appetite: string;
  priorities: string[];
  dealbreakers: string[];
  nice_to_have: string[];
}

/** The company_id a request sends for a vendor that is not listed (ADR 0024). */
export const UNLISTED = "unlisted";

/** routes.EvaluateRequest — weights must name all five agents and sum to 1. */
export interface EvaluateRequest {
  vendor_name: string;
  /** A company_id from GET /companies/search, or UNLISTED. */
  company_id: string;
  /** Only for a vendor the directory has no website for. */
  vendor_website?: string;
  client_profile: ClientProfile;
  weights: Weights;
}

/** 202 Accepted body. */
export interface EvaluateAccepted {
  job_id: string;
  evaluation_id: string;
  vendor_name: string;
  vendor_identity: VendorIdentity;
  status: "pending";
  message: string;
  poll_url: string;
  /** GET it for server-sent progress events (ADR 0051). */
  events_url: string;
}

/** FastAPI / pydantic 422 detail entry. */
export interface ValidationErrorItem {
  type: string;
  loc: (string | number)[];
  msg: string;
  input?: unknown;
  ctx?: Record<string, unknown>;
}

// ── GET /api/v1/jobs/{id} ─────────────────────────────────

export type JobStatus = "pending" | "running" | "complete" | "failed";

/** Job.to_status_dict (+ result when complete, + error when failed). */
export interface Job {
  job_id: string;
  vendor_name: string;
  status: JobStatus;
  current_step: string | null;
  progress: number;
  created_at: string;
  updated_at: string;
  result?: EvaluationResult | null;
  error?: string | null;
}

/** response_data built at the end of routes._run_evaluation_pipeline. */
/** A passage of outside text the prompt-injection check left out. */
export interface InjectionFinding {
  source: string; // "vendor page", "news", "certification evidence"
  where: string; // a URL, an outlet, a certification
  score: number;
  excerpt: string;
}

export interface InjectionCheck {
  status: "checked" | "off" | "unavailable";
  findings: InjectionFinding[];
}

export interface EvaluationResult {
  evaluation_id: string;
  vendor_name: string;
  /** Which company was evaluated; absent on results from before ADR 0024. */
  vendor_identity?: VendorIdentity | null;
  recommendation: Recommendation | null;
  composite_score: number | null;
  risk_score: number | null;
  fit_score: number | null;
  confidence: number | null;
  dealbreaker_status: "clear" | "needs_review" | "hard_reject" | null;
  ofac_status: OfacStatus | null;
  ofac_matches: string[];
  unavailable_agents: string[];
  /**
   * Agents whose output was truncated (forces REVIEW). Absent only on job
   * results stored before routes.py started returning it.
   */
  truncated_agents?: string[];
  /** Agents run on the fallback model (forces REVIEW); absent on older results. */
  fallback_agents?: string[];
  /** Why an unavailable agent has no result; absent on older results. */
  agent_errors?: Record<string, string>;
  /** The prompt-injection check (ADR 0046); absent on older results. */
  injection_check?: InjectionCheck;
  agent_scores: Record<AgentKey, number | null>;
  red_flags: string[];
  final_explanation: string | null;
  certifications_found: string[];
  certification_evidence_tiers: Record<string, EvidenceTier | string>;
  regulatory_frameworks_disclosed: string[];
  cert_evidence: string[];
  edgar_cik: string | null;
  industry: string | null;
}

// ── GET /api/v1/companies/search ──────────────────────────

export interface Listing {
  ticker: string;
  exchange_id: string;
  exchange: string | null;
  mic: string | null;
  yahoo_symbol: string | null;
}

/**
 * A candidate for the picker: a listed company from the directory
 * (Wikidata and the SEC), or a registered one from GLEIF (ADR 0023).
 */
export interface CompanyMatch {
  company_id: string;
  kind: "listed" | "registered";
  name: string;
  also_known_as: string[];
  country: string | null;
  cik: string | null;
  lei: string | null;
  website: string | null;
  listings: Listing[];
  primary_listing: Listing | null;
  /** registered only: e.g. LAPSED */
  registration_status?: string | null;
  /** Older fields, kept by the API */
  ticker: string;
}

export interface CompanySearchResult {
  companies: CompanyMatch[];
  registered_search: "ok" | "unavailable" | "skipped";
  directory: { ready: boolean; companies: number; refreshed_at: string | null; stale: boolean };
}

/** VendorIdentity.as_dict (backend/app/services/companies/identity.py). */
export interface VendorIdentity {
  kind: "listed" | "registered" | "unlisted";
  name: string;
  company_id: string | null;
  names: string[];
  country: string | null;
  yahoo_symbol: string | null;
  exchange: string | null;
  ticker: string | null;
  cik: string | null;
  lei: string | null;
  domain: string | null;
}

// ── GET /api/v1/evaluations ───────────────────────────────

/** Evaluation.to_dict */
export interface EvaluationSummary {
  id: string;
  vendor_name: string;
  company_name: string;
  evaluation_id: string;
  scores: Record<AgentKey | "composite" | "risk" | "fit", number | null>;
  confidence: number | null;
  recommendation: Recommendation | null;
  red_flags: string[] | null;
  /** Which company was evaluated; null for evaluations from before ADR 0024. */
  vendor_identity: VendorIdentity | null;
  created_at: string;
}

// ── GET /api/v1/evaluations/{id}/report ───────────────────

export interface AgentReport {
  score: number | null;
  confidence: number | null;
  explanation: string | null;
  reasoning: string | null;
  evidence: string[];
  red_flags: string[];
}

export type AgentBreakdownEntry = AgentReport | { status: "not run" };

export interface EvaluationReport {
  evaluation_id: string;
  vendor_name: string;
  evaluated_for: string;
  created_at: string;
  recommendation: Recommendation | null;
  scores: {
    composite: number | null;
    risk: number | null;
    fit: number | null;
    confidence: number | null;
  };
  agent_breakdown: Record<AgentKey, AgentBreakdownEntry>;
  red_flags: string[] | null;
  full_explanation: string | null;
  weights_used: Partial<Weights> | null;
}

// ── /api/v1/evaluations/{id}/decisions (ADR 0014) ─────────

export type DecisionChoice = "approve" | "reject";

/** app/services/decisions.py outcome(): final once approved or rejected. */
export type DecisionOutcome = "pending" | "awaiting_second_approval" | "approved" | "rejected";

export interface DecisionRecord {
  decision: DecisionChoice;
  decided_by: string;
  decided_by_name: string | null;
  reason: string | null;
  created_at: string;
}

/** decisions._state, plus `you` on GET (a hint for the UI; POST checks again). */
export interface DecisionState {
  evaluation_id: string;
  ai_recommendation: Recommendation | null;
  /** 2 to approve over an AI REJECT, 1 otherwise. */
  required_approvals: number;
  outcome: DecisionOutcome;
  decisions: DecisionRecord[];
  you?: {
    can_decide: boolean;
    why_not: string | null;
    /** Approving needs a reason (an override of an AI REJECT). */
    reason_required: boolean;
  };
}
