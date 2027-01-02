import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { json, mockFetch, on } from "../test/fetchMock";
import EvaluatePage from "./EvaluatePage";

function renderPage() {
  render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<EvaluatePage />} />
        <Route path="/jobs/:jobId" element={<p>job page</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

const OKTA = {
  company_id: "wd:Q55627388", kind: "listed", name: "Okta, Inc.", also_known_as: ["Okta"], country: "US",
  cik: "0001660134", lei: null, website: "https://www.okta.com/",
  listings: [{ ticker: "OKTA", exchange_id: "Q82059", exchange: "Nasdaq", mic: "XNAS", yahoo_symbol: "OKTA" }],
  primary_listing: { ticker: "OKTA", exchange_id: "Q82059", exchange: "Nasdaq", mic: "XNAS", yahoo_symbol: "OKTA" },
  ticker: "OKTA",
};
const STORE = {
  ...OKTA, company_id: "wd:Q7727445", name: "The Container Store", website: null, cik: null,
  listings: [{ ticker: "TCS", exchange_id: "Q13677", exchange: "New York Stock Exchange", mic: "XNYS", yahoo_symbol: "TCS" }],
  primary_listing: { ticker: "TCS", exchange_id: "Q13677", exchange: "New York Stock Exchange", mic: "XNYS", yahoo_symbol: "TCS" },
  ticker: "TCS",
};
const REGISTERED = {
  company_id: "lei:5493001KJTIIGC8Y1R12", kind: "registered", name: "OKTA GMBH", also_known_as: [], country: "DE",
  cik: null, lei: "5493001KJTIIGC8Y1R12", website: null, listings: [], primary_listing: null, ticker: "",
  registration_status: "ISSUED",
};
const DIRECTORY = { ready: true, companies: 20486, refreshed_at: "2026-12-23T15:27:10+00:00", stale: false };

const companySearch = on("GET", "/api/v1/companies/search", () =>
  json(200, { companies: [OKTA, STORE, REGISTERED], registered_search: "ok", directory: DIRECTORY }),
);

const accepted = on("POST", "/api/v1/evaluate", () =>
  json(202, { job_id: "job-abc", evaluation_id: "eval-1", vendor_name: "Okta, Inc.", status: "pending",
              message: "", poll_url: "/api/v1/jobs/job-abc", events_url: "/api/v1/jobs/job-abc/events" }));

function postedBody(fetchMock: ReturnType<typeof mockFetch>) {
  const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
  return post ? JSON.parse(post[1]!.body as string) : null;
}

async function fillClient(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Company name"), "Acme Corp");
  await user.type(screen.getByLabelText("Industry"), "Financial Services");
  await user.type(screen.getByLabelText("Contract value (USD)"), "500000");
}

async function fillValidForm(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Vendor"), "Okt");
  await user.click(await screen.findByRole("option", { name: /Okta, Inc\./ }));
  await user.type(screen.getByLabelText("Company name"), "Acme Corp");
  await user.type(screen.getByLabelText("Industry"), "Financial Services");
  await user.type(screen.getByLabelText("Contract value (USD)"), "500000");
  await user.type(screen.getByLabelText("Priorities"), "24/7 support{Enter}");
  await user.type(screen.getByLabelText("Dealbreakers"), "no SOC 2 Type 2 report{Enter}");
}

// Typing into a whole form is the slowest thing in the suite; on a busy
// machine a test brushed the default 5 s limit, so allow more headroom.
vi.setConfig({ testTimeout: 15_000 });

afterEach(() => vi.unstubAllGlobals());

test("submits the exact request body the backend expects and opens the job", async () => {
  const fetchMock = mockFetch(companySearch, accepted);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));

  expect(await screen.findByText("job page")).toBeInTheDocument();
  const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST")!;
  expect(JSON.parse(post[1]!.body as string)).toEqual({
    vendor_name: "Okta, Inc.",
    company_id: "wd:Q55627388",
    client_profile: {
      company_name: "Acme Corp", industry: "Financial Services", contract_value: 500000,
      contract_years: 3, risk_appetite: "medium", priorities: ["24/7 support"],
      dealbreakers: ["no SOC 2 Type 2 report"], nice_to_have: [],
    },
    weights: { financial: 0.3, compliance: 0.25, operational: 0.2, reputation: 0.1, strategic: 0.15 },
  });
});

test("shows 422 validation errors from the server next to the fields", async () => {
  mockFetch(
    companySearch,
    on("POST", "/api/v1/evaluate", () =>
      json(422, {
        detail: [
          { type: "value_error", loc: ["body", "weights"], msg: "Value error, weights must sum to 1.0, got 1.0500" },
          { type: "float_parsing", loc: ["body", "client_profile", "contract_value"], msg: "Input should be a valid number" },
          { type: "extra", loc: ["body", "client_profile", "something_else"], msg: "Unexpected field" },
        ],
      })),
  );
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));

  expect(await screen.findByText("weights must sum to 1.0, got 1.0500")).toBeInTheDocument();
  expect(screen.getByText("Input should be a valid number")).toBeInTheDocument();
  expect(screen.getByText(/client_profile\.something_else: Unexpected field/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start evaluation" })).toBeEnabled();
});

test("does not submit when weights don't sum to 1", async () => {
  const fetchMock = mockFetch(companySearch);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  const financial = screen.getByLabelText("Financial");
  await user.clear(financial);
  await user.type(financial, "0.5");

  expect(screen.getByTestId("weights-total")).toHaveTextContent("Total: 1.20");
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  expect(screen.getByRole("alert")).toHaveTextContent(/must add up to 1\.00/);
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

test("requires vendor, company, industry and contract value", async () => {
  const fetchMock = mockFetch(companySearch);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  expect(screen.getByText("Enter the vendor to evaluate.")).toBeInTheDocument();
  expect(screen.getByText("Enter your company name.")).toBeInTheDocument();
  expect(screen.getByText("Enter your industry.")).toBeInTheDocument();
  expect(screen.getByText("Enter a contract value greater than 0.")).toBeInTheDocument();
  expect(fetchMock).not.toHaveBeenCalled();
});

test("reports an unreachable API", async () => {
  mockFetch(companySearch, on("POST", "/api/v1/evaluate", () => {
    throw new TypeError("Failed to fetch");
  }));
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(/Could not reach the VendorIQ API/));
});

// ── Which company (ADR 0024) ──────────────────────────────

test("each match says where it is listed, and the list ends with not listed", async () => {
  mockFetch(companySearch);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Okt");
  expect(await screen.findByRole("option", { name: /Okta, Inc\.\s*Nasdaq · OKTA · US/ })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: /OKTA GMBH\s*Registered company, not listed · DE/ })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: /None of these: “Okt” is not listed/ })).toBeInTheDocument();
});

test("a typed name is not evaluated until the user picks a company or not listed", async () => {
  const fetchMock = mockFetch(companySearch, accepted);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Okta");
  await fillClient(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  expect(screen.getByText(/Pick the vendor from the list, or choose that it is not listed/)).toBeInTheDocument();
  expect(postedBody(fetchMock)).toBeNull();
});

test("the chosen company is shown, and editing the name clears the choice", async () => {
  mockFetch(companySearch);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "TCS");
  await user.click(await screen.findByRole("option", { name: /The Container Store/ }));
  expect(screen.getByTestId("vendor-choice")).toHaveTextContent(
    "Evaluating The Container Store (New York Stock Exchange · TCS · US)",
  );
  await user.type(screen.getByLabelText("Vendor"), "x");
  expect(screen.queryByTestId("vendor-choice")).not.toBeInTheDocument();
});

test("not listed sends unlisted, with the website the user gives", async () => {
  const fetchMock = mockFetch(companySearch, accepted);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Vanta");
  await user.click(await screen.findByRole("option", { name: /None of these: “Vanta” is not listed/ }));
  expect(screen.getByTestId("vendor-choice")).toHaveTextContent(/Vanta as a company that is not listed/);
  await user.type(screen.getByLabelText("Vendor website (optional)"), "https://www.vanta.com");
  await fillClient(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  expect(await screen.findByText("job page")).toBeInTheDocument();
  expect(postedBody(fetchMock)).toMatchObject({
    vendor_name: "Vanta", company_id: "unlisted", vendor_website: "https://www.vanta.com",
  });
});

test("a website that is not a web address is refused before sending", async () => {
  const fetchMock = mockFetch(companySearch, accepted);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Vanta");
  await user.click(await screen.findByRole("option", { name: /is not listed/ }));
  await user.type(screen.getByLabelText("Vendor website (optional)"), "vanta");
  await fillClient(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  expect(screen.getByText("Enter a web address, e.g. https://www.example.com")).toBeInTheDocument();
  expect(postedBody(fetchMock)).toBeNull();
});

test("no website is asked for a company the directory has one for", async () => {
  mockFetch(companySearch);
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Okt");
  await user.click(await screen.findByRole("option", { name: /Okta, Inc\./ }));
  expect(screen.queryByLabelText("Vendor website (optional)")).not.toBeInTheDocument();
});

test("says when the company directory is not loaded", async () => {
  mockFetch(on("GET", "/api/v1/companies/search", () =>
    json(200, { companies: [], registered_search: "ok", directory: { ...DIRECTORY, ready: false, companies: 0 } })));
  const user = userEvent.setup({ delay: null });
  renderPage();
  await user.type(screen.getByLabelText("Vendor"), "Okta");
  expect(await screen.findByText(/company directory is not loaded yet/)).toBeInTheDocument();
  expect(screen.getByRole("option", { name: /“Okta” is not listed/ })).toBeInTheDocument();
});

test("a server that asks for a choice is shown its message", async () => {
  mockFetch(companySearch, on("POST", "/api/v1/evaluate", () =>
    json(409, { detail: { error: "company_choice_required", message: "'Okta' matches 1 company", candidates: [] } })));
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  await user.click(screen.getByRole("button", { name: "Start evaluation" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("'Okta' matches 1 company"));
});

test("a resubmitted form sends the same Idempotency-Key, and an edit a new one", async () => {
  const fetchMock = mockFetch(
    companySearch,
    on("POST", "/api/v1/evaluate", () => json(503, { detail: "The evaluation service is unavailable" })),
  );
  const user = userEvent.setup({ delay: null });
  renderPage();
  await fillValidForm(user);
  const submit = screen.getByRole("button", { name: "Start evaluation" });
  await user.click(submit);
  await screen.findByText(/unavailable/);
  await user.click(submit);
  await user.type(screen.getByLabelText("Company name"), " Ltd");
  await user.click(submit);

  const keys = fetchMock.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([, init]) => (init!.headers as Record<string, string>)["Idempotency-Key"]);
  expect(keys).toHaveLength(3);
  expect(keys[0]).toMatch(/^[0-9a-f]{32}$/);
  expect(keys[1]).toBe(keys[0]);
  expect(keys[2]).not.toBe(keys[0]);
});
