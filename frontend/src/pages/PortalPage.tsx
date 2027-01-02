import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../api/client";
import {
  getPortal,
  getQuestionnaire,
  saveAnswers,
  uploadDocument,
  type Answer,
  type PortalCredential,
  type PortalEngagement,
  type Questionnaire,
} from "../api/portal";
import { useAuthClient } from "../auth/AuthProvider";
import { ErrorIcon, LogoMark, Spinner } from "../components/Icons";
import { formatDate } from "../lib/format";

/** Where the invite token waits after it is taken out of the address bar. */
export const INVITE_KEY = "vendoriq.portal.invite";
const POLL_MS = 4000;
const ANSWER_LABELS: Record<Answer, string> = { yes: "Yes", no: "No", not_applicable: "Not applicable" };

/**
 * The invite token from the link's fragment (never sent to a server), kept
 * for this tab only and removed from the address bar, so it doesn't stay
 * on screen, in history or in a screenshot.
 */
export function takeInviteToken(): string | null {
  const fromHash = window.location.hash.replace(/^#/, "").trim();
  if (fromHash) {
    window.sessionStorage.setItem(INVITE_KEY, fromHash);
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    return fromHash;
  }
  return window.sessionStorage.getItem(INVITE_KEY);
}

type Draft = Record<string, { answer: Answer; comment: string }>;

export default function PortalPage() {
  const client = useAuthClient();
  const [cred, setCred] = useState<PortalCredential | null | undefined>(undefined);
  const [engagement, setEngagement] = useState<PortalEngagement | null>(null);
  const [questions, setQuestions] = useState<Questionnaire | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [error, setError] = useState<string | null>(null);
  const [uploadNote, setUploadNote] = useState<string | null>(null);
  const [busy, setBusy] = useState<"upload" | "save" | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  // Who is asking: the invite link, else a signed-in vendor contact
  useEffect(() => {
    const token = takeInviteToken();
    if (token) {
      setCred({ kind: "invite", token });
      return;
    }
    if (!client) {
      setCred(null);
      return;
    }
    client
      .getUser()
      .then((user) => setCred(user && !user.expired ? { kind: "contact", accessToken: user.access_token } : null))
      .catch(() => setCred(null));
  }, [client]);

  const load = useCallback(async (c: PortalCredential) => {
    try {
      const [eng, q] = await Promise.all([getPortal(c), getQuestionnaire(c)]);
      setEngagement(eng);
      setQuestions(q);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load the portal.");
    }
  }, []);

  useEffect(() => {
    if (cred) void load(cred);
  }, [cred, load]);

  // Refresh while a document is still being read
  const waiting = engagement?.documents.some((d) => d.parse_status === "pending" || d.parse_status === "parsing");
  useEffect(() => {
    if (!cred || !waiting) return;
    const timer = window.setInterval(() => void load(cred), POLL_MS);
    return () => window.clearInterval(timer);
  }, [cred, waiting, load]);

  const changed = useMemo(() => Object.keys(draft).length, [draft]);

  async function onUpload(file: File | undefined) {
    if (!file || !cred || !engagement) return;
    setBusy("upload");
    setUploadNote(null);
    try {
      const result = await uploadDocument(cred, file, engagement.direct_upload);
      setUploadNote(
        result.duplicate
          ? `${result.filename} was already uploaded${result.reparse_queued ? "; it will be read again." : "."}`
          : `${result.filename} uploaded. It is being read now.`,
      );
      await load(cred);
    } catch (err) {
      setUploadNote(err instanceof Error ? err.message : "The upload failed.");
    } finally {
      setBusy(null);
      if (fileInput.current) fileInput.current.value = "";
    }
  }

  async function onSave() {
    if (!cred || !changed) return;
    setBusy("save");
    try {
      const saved = await saveAnswers(cred, draft);
      setQuestions(saved);
      setDraft({});
      setError(null);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Could not save the answers.");
    } finally {
      setBusy(null);
    }
  }

  function pick(id: string, answer: Answer, comment?: string) {
    const current = questions?.answers[id];
    setDraft((d) => ({ ...d, [id]: { answer, comment: comment ?? d[id]?.comment ?? current?.comment ?? "" } }));
  }

  return (
    <div className="min-h-screen bg-background-200">
      <header className="border-b border-gray-400 bg-background-100">
        <div className="mx-auto flex h-14 max-w-4xl items-center gap-2 px-4 text-[15px] font-semibold tracking-tight text-gray-1000 sm:px-6">
          <LogoMark />
          VendorIQ vendor portal
        </div>
      </header>
      <main className="mx-auto w-full max-w-4xl px-4 py-8 sm:px-6 sm:py-10">
        {cred === undefined && (
          <p className="flex items-center gap-2 text-sm text-gray-900">
            <Spinner />
            Loading…
          </p>
        )}
        {cred === null && (
          <div className="card mx-auto max-w-md text-center">
            <h1 className="page-title">Vendor portal</h1>
            <p className="page-description">
              Open the link from your invitation, or sign in if you were invited as a vendor contact.
            </p>
            {client && (
              <button
                type="button"
                className="btn-primary mt-6 w-full"
                onClick={() => void client.signinRedirect({ returnTo: "/portal" })}
              >
                Sign in
              </button>
            )}
          </div>
        )}
        {error && (
          <p role="alert" className="note note-error mb-6">
            <ErrorIcon className="note-icon text-red-900" />
            <span>{error}</span>
          </p>
        )}
        {engagement && (
          <>
            <h1 className="page-title">{engagement.company_name} asks for your security documents</h1>
            <p className="page-description">
              For {engagement.vendor_name}
              {engagement.signed_in_as === "invite" && <> · this link works until {formatDate(engagement.invite_expires_at)}</>}
            </p>

            <section className="card mt-8 space-y-4" aria-labelledby="docs-title">
              <h2 id="docs-title" className="section-title">
                Documents
              </h2>
              <p className="section-description">
                Your SOC 2 report and ISO 27001 certificate, as PDFs up to{" "}
                {Math.round(engagement.max_upload_bytes / (1024 * 1024))} MB. Every file is scanned for malware.
              </p>
              <label className="btn-secondary cursor-pointer">
                {busy === "upload" ? "Uploading…" : "Upload a PDF"}
                <input
                  ref={fileInput}
                  type="file"
                  accept="application/pdf,.pdf"
                  className="sr-only"
                  disabled={busy !== null}
                  onChange={(e) => void onUpload(e.target.files?.[0])}
                />
              </label>
              {uploadNote && (
                <p role="status" className="hint">
                  {uploadNote}
                </p>
              )}
              {engagement.documents.length > 0 && (
                <ul className="divide-y divide-gray-400 text-sm">
                  {engagement.documents.map((d) => (
                    <li key={d.id} className="flex items-center justify-between gap-4 py-2">
                      <span className="min-w-0 truncate">{d.filename}</span>
                      <span className="text-13 text-gray-900">
                        {d.parse_status === "parsed"
                          ? "Read"
                          : d.parse_status === "failed"
                            ? `Couldn't be read: ${d.parse_error ?? "upload it again"}`
                            : "Reading…"}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </section>

            {questions && (
              <section className="card mt-8 space-y-6" aria-labelledby="q-title">
                <div>
                  <h2 id="q-title" className="section-title">
                    {questions.questionnaire.title}
                  </h2>
                  <p className="section-description">
                    Answer what you can and save as you go. Some answers are suggested from your documents: check them,
                    then save to confirm.
                  </p>
                </div>
                {questions.questionnaire.sections.map((section) => (
                  <fieldset key={section.id} className="space-y-4">
                    <legend className="label">{section.title}</legend>
                    {section.questions.map((q) => {
                      const saved = questions.answers[q.id];
                      const shown = draft[q.id] ?? { answer: saved?.answer ?? null, comment: saved?.comment ?? "" };
                      const locked = Boolean(saved?.locked);
                      return (
                        <div key={q.id} className="space-y-2 border-t border-gray-400 pt-3">
                          <p className="text-sm text-gray-1000">
                            <span className="font-mono text-13 text-gray-900">{q.id}</span> {q.text}
                          </p>
                          <div role="radiogroup" aria-label={q.id} className="flex flex-wrap gap-3 text-sm">
                            {(Object.keys(ANSWER_LABELS) as Answer[]).map((a) => (
                              <label key={a} className="flex items-center gap-1.5">
                                <input
                                  type="radio"
                                  name={q.id}
                                  value={a}
                                  checked={shown.answer === a}
                                  disabled={locked}
                                  onChange={() => pick(q.id, a)}
                                />
                                {ANSWER_LABELS[a]}
                              </label>
                            ))}
                          </div>
                          {saved?.status === "suggested" && saved.source && !draft[q.id] && (
                            <p className="hint">
                              Suggested from {saved.source.filename ?? "your document"}
                              {saved.source.page ? `, page ${saved.source.page}` : ""}: “{saved.source.quote}”
                            </p>
                          )}
                          {locked && <p className="hint">Reviewed by {engagement.company_name}.</p>}
                          {!locked && shown.answer && (
                            <input
                              className="input"
                              aria-label={`${q.id} comment`}
                              placeholder="Comment (optional)"
                              maxLength={2000}
                              value={shown.comment}
                              onChange={(e) => pick(q.id, shown.answer as Answer, e.target.value)}
                            />
                          )}
                        </div>
                      );
                    })}
                  </fieldset>
                ))}
                <div className="flex items-center justify-between border-t border-gray-400 pt-6">
                  <span className="text-13 text-gray-900">
                    {changed ? `${changed} unsaved` : "All changes saved"}
                  </span>
                  <button type="button" className="btn-primary px-5" disabled={!changed || busy !== null} onClick={() => void onSave()}>
                    {busy === "save" ? "Saving…" : "Save answers"}
                  </button>
                </div>
              </section>
            )}
          </>
        )}
      </main>
      {/* Required by the Llama 4 Community License (uploads are screened, ADR 0046) */}
      <footer className="border-t border-gray-400 px-4 py-4 text-center text-xs text-gray-900">Built with Llama</footer>
    </div>
  );
}
