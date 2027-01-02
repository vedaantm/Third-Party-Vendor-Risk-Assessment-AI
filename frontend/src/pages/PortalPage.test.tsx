import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { PortalEngagement, Questionnaire } from "../api/portal";
import { json, mockFetch, on } from "../test/fetchMock";
import PortalPage, { INVITE_KEY } from "./PortalPage";

const engagement: PortalEngagement = {
  vendor_name: "Northwind",
  company_name: "Acme Corp",
  status: "invited",
  invite_expires_at: "2027-01-09T00:00:00+00:00",
  documents: [],
  signed_in_as: "invite",
  direct_upload: false,
  max_upload_bytes: 25 * 1024 * 1024,
};

const questionnaire: Questionnaire = {
  questionnaire: {
    id: "vendoriq_security",
    version: 1,
    title: "VendorIQ security questionnaire",
    description: "",
    sections: [
      {
        id: "GRC",
        title: "Governance, risk and compliance",
        questions: [
          { id: "GRC-01", text: "Do you have a current SOC 2 Type 2 report?", autofill: true },
          { id: "IAM-01", text: "Is MFA required?", autofill: false },
        ],
      },
    ],
  },
  answers: {
    "GRC-01": {
      status: "suggested",
      answer: "yes",
      comment: "",
      source: { document_id: "d1", filename: "soc2.pdf", page: 1, quote: "SOC 2 Type 2 Report" },
      locked: false,
    },
    "IAM-01": { status: "unanswered", answer: null, comment: "", source: null },
  },
  progress: { total: 2, suggested: 1, unanswered: 1 },
};

afterEach(() => {
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

test("the invite comes from the fragment, leaves the address bar and goes only in the header", async () => {
  window.history.replaceState(null, "", "/portal#secret-token");
  const fetchMock = mockFetch(
    on("GET", "/api/v1/portal", () => json(200, engagement)),
    on("GET", "/api/v1/portal/questionnaire", () => json(200, questionnaire)),
  );
  render(<PortalPage />);

  expect(await screen.findByText("Acme Corp asks for your security documents")).toBeInTheDocument();
  expect(window.location.hash).toBe("");
  expect(window.sessionStorage.getItem(INVITE_KEY)).toBe("secret-token");
  for (const [url, init] of fetchMock.mock.calls) {
    expect(String(url)).not.toContain("secret-token");
    expect((init?.headers as Record<string, string>).Authorization).toBe("Invite secret-token");
  }
  // The suggestion shows where it came from
  expect(screen.getByText(/Suggested from soc2.pdf, page 1/)).toBeInTheDocument();
});

test("answers are saved as the vendor's own", async () => {
  window.sessionStorage.setItem(INVITE_KEY, "t");
  let saved: unknown = null;
  mockFetch(
    on("GET", "/api/v1/portal", () => json(200, engagement)),
    on("GET", "/api/v1/portal/questionnaire", () => json(200, questionnaire)),
    on("PUT", "/api/v1/portal/questionnaire/answers", (_url, init) => {
      saved = JSON.parse(String(init?.body));
      return json(200, { ...questionnaire, saved: ["IAM-01"] });
    }),
  );
  const user = userEvent.setup();
  render(<PortalPage />);

  const mfa = await screen.findByRole("radiogroup", { name: "IAM-01" });
  await user.click(mfa.querySelector('input[value="yes"]')!);
  await user.click(screen.getByRole("button", { name: "Save answers" }));
  expect(saved).toEqual({ answers: { "IAM-01": { answer: "yes", comment: "" } } });
});

test("a file goes through the API when the bucket can't take it directly", async () => {
  window.sessionStorage.setItem(INVITE_KEY, "t");
  const uploads: string[] = [];
  mockFetch(
    on("GET", "/api/v1/portal", () => json(200, { ...engagement, direct_upload: true })),
    on("GET", "/api/v1/portal/questionnaire", () => json(200, questionnaire)),
    on("POST", "/api/v1/portal/documents/upload-url", () => json(409, { detail: "direct_upload_unavailable" })),
    on("POST", "/api/v1/portal/documents", () => {
      uploads.push("api");
      return json(201, { id: "d2", filename: "iso.pdf", size_bytes: 5, parse_status: "pending", parse_error: null,
                         created_at: "2027-01-02T00:00:00+00:00", duplicate: false, reparse_queued: false });
    }),
  );
  const user = userEvent.setup();
  render(<PortalPage />);
  await screen.findByText("Upload a PDF");
  const input = document.querySelector('input[type="file"]') as HTMLInputElement;
  await user.upload(input, new File(["%PDF-1.7"], "iso.pdf", { type: "application/pdf" }));
  expect(await screen.findByText(/iso.pdf uploaded/)).toBeInTheDocument();
  expect(uploads).toEqual(["api"]);
});

test("without an invite or a sign-in it explains how to get in", async () => {
  render(<PortalPage />);
  expect(await screen.findByText(/Open the link from your invitation/)).toBeInTheDocument();
});
