/**
 * The vendor portal's calls (ADR 0005, ADR 0052). A portal caller is
 * either an invite link's token or a signed-in vendor contact; neither is
 * the app's own sign-in, so these don't go through client.ts's hooks.
 */
import { API_BASE_URL, ApiError } from "./client";

const API = `${API_BASE_URL}/api/v1`;

export type PortalCredential = { kind: "invite"; token: string } | { kind: "contact"; accessToken: string };

export interface PortalDocument {
  id: string;
  filename: string;
  size_bytes: number;
  parse_status: "pending" | "parsing" | "parsed" | "failed";
  parse_error: string | null;
  created_at: string;
}

export interface PortalEngagement {
  vendor_name: string;
  company_name: string;
  status: string;
  invite_expires_at: string;
  documents: PortalDocument[];
  signed_in_as: "invite" | "contact";
  direct_upload: boolean;
  max_upload_bytes: number;
}

export type Answer = "yes" | "no" | "not_applicable";

export interface QuestionnaireAnswer {
  status: "suggested" | "answered" | "accepted" | "edited" | "unanswered";
  answer: Answer | null;
  comment: string;
  source: { document_id: string; filename: string | null; page: number | null; quote: string | null } | null;
  locked?: boolean;
}

export interface Questionnaire {
  questionnaire: {
    id: string;
    version: number;
    title: string;
    description: string;
    sections: { id: string; title: string; questions: { id: string; text: string; autofill: boolean }[] }[];
  };
  answers: Record<string, QuestionnaireAnswer>;
  progress: Record<string, number>;
}

export interface UploadResult extends PortalDocument {
  duplicate: boolean;
  reparse_queued: boolean;
}

function authorization(cred: PortalCredential): string {
  return cred.kind === "invite" ? `Invite ${cred.token}` : `Bearer ${cred.accessToken}`;
}

async function call<T>(cred: PortalCredential, path: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API}${path}`, {
      ...init,
      headers: {
        Accept: "application/json",
        ...(typeof init.body === "string" ? { "Content-Type": "application/json" } : {}),
        ...(init.headers as Record<string, string> | undefined),
        Authorization: authorization(cred),
      },
    });
  } catch {
    throw new ApiError(0, `Could not reach the VendorIQ API at ${API_BASE_URL}.`);
  }
  if (response.ok) return (await response.json()) as T;
  let detail: unknown = null;
  try {
    detail = ((await response.json()) as { detail?: unknown }).detail;
  } catch {
    /* non-JSON */
  }
  const message =
    response.status === 404
      ? "This link has expired or was replaced. Ask your contact for a new one."
      : typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map(String).join("; ")
          : ((detail as { message?: string } | null)?.message ?? `Request failed (${response.status}).`);
  throw new ApiError(response.status, message);
}

export function getPortal(cred: PortalCredential) {
  return call<PortalEngagement>(cred, "/portal");
}

export function getQuestionnaire(cred: PortalCredential) {
  return call<Questionnaire>(cred, "/portal/questionnaire");
}

export function saveAnswers(cred: PortalCredential, answers: Record<string, { answer: Answer; comment?: string }>) {
  return call<Questionnaire & { saved: string[] }>(cred, "/portal/questionnaire/answers", {
    method: "PUT",
    body: JSON.stringify({ answers }),
  });
}

export function uploadThroughApi(cred: PortalCredential, file: File) {
  const form = new FormData();
  form.append("file", file, file.name);
  return call<UploadResult>(cred, "/portal/documents", { method: "POST", body: form });
}

interface DirectForm {
  upload_id: string;
  url: string;
  fields: Record<string, string>;
  complete_path: string;
}

/**
 * Straight to the bucket with a presigned form, then completed through the
 * API (checked and scanned there). If the bucket can't be used (local
 * storage, CORS not set up, a network error), the file goes through the
 * API instead: the same checks either way.
 */
export async function uploadDocument(cred: PortalCredential, file: File, direct: boolean): Promise<UploadResult> {
  if (!direct) return uploadThroughApi(cred, file);
  let form: DirectForm;
  try {
    form = await call<DirectForm>(cred, "/portal/documents/upload-url", {
      method: "POST",
      body: JSON.stringify({ filename: file.name }),
    });
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) return uploadThroughApi(cred, file);
    throw err;
  }
  const body = new FormData();
  for (const [name, value] of Object.entries(form.fields)) body.append(name, value);
  body.append("file", file, file.name); // last: S3 ignores fields after the file
  let sent: Response | null = null;
  try {
    sent = await fetch(form.url, { method: "POST", body });
  } catch {
    sent = null; // CORS or network: fall back
  }
  if (!sent || !sent.ok) {
    if (sent && sent.status >= 400 && sent.status < 500 && file.size > 0) {
      // The bucket refused it by its policy (too large, wrong type)
      const text = await sent.text().catch(() => "");
      if (/EntityTooLarge/.test(text)) throw new ApiError(413, "The file is larger than the upload limit.");
    }
    return uploadThroughApi(cred, file);
  }
  const path = form.complete_path.replace(/^\/api\/v1/, "");
  return call<UploadResult>(cred, path, { method: "POST", body: JSON.stringify({ filename: file.name }) });
}
