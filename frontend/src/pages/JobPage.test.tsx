import { act, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { Job } from "../api/types";
import { parseEvent } from "../api/client";
import { MAX_CONSECUTIVE_ERRORS, RETRY_MS } from "../hooks/useJobEvents";
import { json, mockFetch } from "../test/fetchMock";
import { completedJob, evaluationReport } from "../test/fixtures";
import JobPage from "./JobPage";

function job(overrides: Partial<Job>): Job {
  return {
    job_id: "job-1", vendor_name: "Okta", status: "running", current_step: null, progress: 0,
    created_at: "2026-10-17T10:00:00+00:00", updated_at: "2026-10-17T10:00:00+00:00", ...overrides,
  };
}

/** A server-sent events stream of these job states, as the API sends it. */
function sse(...jobs: Job[]): Response {
  const body = "retry: 3000\n\n" + jobs.map((j) => `event: job\ndata: ${JSON.stringify(j)}\n\n`).join(": keep-alive\n\n");
  return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

/** Serve a sequence of job states (or errors), one stream per connection. */
function serveJobs(...steps: (Job | Error | Response)[]) {
  let i = 0;
  return mockFetch((url) => {
    if (url.pathname === "/api/v1/evaluations/eval-1a2b3c4d/report") return json(200, evaluationReport());
    if (url.pathname !== "/api/v1/jobs/job-1/events") return undefined;
    const step = steps[Math.min(i++, steps.length - 1)]!;
    if (step instanceof Error) throw step;
    if (step instanceof Response) return step;
    return sse(step);
  });
}

function renderJob() {
  render(
    <MemoryRouter initialEntries={["/jobs/job-1"]}>
      <Routes>
        <Route path="/jobs/:jobId" element={<JobPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

/** The next connection: a stream that ended early is opened again after RETRY_MS. */
async function nextPoll() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(RETRY_MS);
  });
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test("shows progress and step, then stops following when complete", async () => {
  const fetchMock = serveJobs(
    job({ status: "running", progress: 40, current_step: "Running financial analysis agent..." }),
    completedJob(),
  );
  renderJob();
  await act(async () => {});
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
  expect(screen.getByText("Running financial analysis agent...")).toBeInTheDocument();

  await nextPoll();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Okta", level: 1 })).toBeInTheDocument();
  expect(screen.getByText("REVIEW")).toBeInTheDocument();
  expect(screen.getByText("current_ratio 1.8 [Yahoo Finance]")).toBeInTheDocument(); // report evidence loaded
  const callsAtCompletion = fetchMock.mock.calls.filter(([u]) => String(u).includes("/jobs/")).length;
  await nextPoll();
  await nextPoll();
  expect(fetchMock.mock.calls.filter(([u]) => String(u).includes("/jobs/")).length).toBe(callsAtCompletion);
});

test("shows the error when the job failed", async () => {
  serveJobs(job({ status: "failed", progress: 15, error: "RuntimeError: yfinance exploded" }));
  renderJob();
  await act(async () => {});
  expect(screen.getByRole("alert")).toHaveTextContent("The evaluation of Okta failed.");
  expect(screen.getByRole("alert")).toHaveTextContent("RuntimeError: yfinance exploded");
});

test("keeps following through a transient network error", async () => {
  serveJobs(new TypeError("Failed to fetch"), job({ progress: 66, current_step: "Running operational analysis agent..." }));
  renderJob();
  await act(async () => {});
  expect(screen.getByText(/Having trouble reaching the server/)).toBeInTheDocument();
  await nextPoll();
  expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "66");
  expect(screen.queryByText(/Having trouble reaching the server/)).not.toBeInTheDocument();
});

test(`stops after ${MAX_CONSECUTIVE_ERRORS} consecutive errors`, async () => {
  serveJobs(new TypeError("Failed to fetch"));
  renderJob();
  await act(async () => {});
  for (let i = 1; i < MAX_CONSECUTIVE_ERRORS; i++) await nextPoll();
  expect(screen.getByRole("alert")).toHaveTextContent(/Stopped following progress/);
});

test("an unknown job id is reported, not followed forever", async () => {
  serveJobs(json(404, { detail: "Job job-1 not found" }));
  renderJob();
  await act(async () => {});
  expect(screen.getByRole("alert")).toHaveTextContent("This evaluation job doesn't exist.");
});

test("every update of one stream is shown, and a finished stream is not reopened", async () => {
  const fetchMock = serveJobs(
    sse(job({ progress: 20, current_step: "Collecting data" }), job({ progress: 60, current_step: "Agents" }), completedJob()),
  );
  renderJob();
  await act(async () => {});
  expect(screen.getByRole("heading", { name: "Okta", level: 1 })).toBeInTheDocument();
  await nextPoll();
  expect(fetchMock.mock.calls.filter(([u]) => String(u).includes("/events")).length).toBe(1);
});

test("an event is read with its fields; comments and other events are not jobs", () => {
  expect(parseEvent(`event: job\ndata: ${JSON.stringify(job({ progress: 5 }))}`)?.progress).toBe(5);
  expect(parseEvent(": keep-alive")).toBeNull();
  expect(parseEvent("retry: 3000")).toBeNull();
  expect(parseEvent('event: other\ndata: {"progress": 1}')).toBeNull();
});
