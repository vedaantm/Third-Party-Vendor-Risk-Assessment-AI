import { StrictMode } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { User } from "oidc-client-ts";
import App from "../App";
import { listEvaluations } from "../api/client";
import { json, mockFetch, on } from "../test/fetchMock";
import { AuthProvider, IDLE_SIGNED_OUT, safeReturnTo, useAuth } from "./AuthProvider";
import type { AuthClient, SignInState } from "./oidc";

const ACCESS_TOKEN = "access-token-for-tests";

function signedInUser(overrides: Partial<ConstructorParameters<typeof User>[0]> = {}) {
  return new User({
    access_token: ACCESS_TOKEN,
    id_token: "id-token-for-tests",
    token_type: "Bearer",
    profile: { sub: "u1", iss: "http://kc", aud: "vendoriq-web", exp: 0, iat: 0, name: "Alan Analyst" },
    expires_at: Math.floor(Date.now() / 1000) + 300,
    ...overrides,
  });
}

function fakeClient(user: User | null = null) {
  let sessionLost: () => void = () => {};
  let stored = user; // like oidc-client-ts's user store
  const client = {
    getUser: vi.fn(async () => stored),
    signinRedirect: vi.fn(async (_state: SignInState) => {}),
    stepUp: vi.fn(async (_state: SignInState) => {}),
    signinCallback: vi.fn(async () => (stored = signedInUser({ userState: { returnTo: "/history?x=1" } }))),
    signoutRedirect: vi.fn(async (_user: User | null) => {}),
    onSessionLost: vi.fn((cb: () => void) => {
      sessionLost = cb;
      return () => {};
    }),
  } satisfies AuthClient;
  return { client, loseSession: () => sessionLost() };
}

function Where() {
  const location = useLocation();
  return <p data-testid="where">{`${location.pathname}${location.search}`}</p>;
}

function renderAt(path: string, client: AuthClient, page = <App />) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider client={client}>
        <Routes>
          <Route path="*" element={page} />
        </Routes>
        <Where />
      </AuthProvider>
    </MemoryRouter>,
  );
}

afterEach(() => vi.unstubAllGlobals());

test("an unauthenticated visit goes to sign-in and remembers the page", async () => {
  const { client } = fakeClient(null);
  renderAt("/history?limit=5", client);
  await waitFor(() => expect(client.signinRedirect).toHaveBeenCalledTimes(1));
  expect(client.signinRedirect).toHaveBeenCalledWith({ returnTo: "/history?limit=5" });
  expect(screen.queryByRole("link", { name: "History" })).not.toBeInTheDocument();
  expect(screen.getByText("Signing in…")).toBeInTheDocument();
});

test("an expired session also goes to sign-in", async () => {
  const { client } = fakeClient(signedInUser({ expires_at: Math.floor(Date.now() / 1000) - 10 }));
  renderAt("/", client);
  await waitFor(() => expect(client.signinRedirect).toHaveBeenCalledWith({ returnTo: "/" }));
});

test("the sign-in callback completes and returns to the remembered page", async () => {
  const { client } = fakeClient(null);
  renderAt("/auth/callback?code=abc&state=xyz", client);
  await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/history?x=1"));
  expect(client.signinCallback).toHaveBeenCalledTimes(1);
  expect(client.signinRedirect).not.toHaveBeenCalled();
  expect(await screen.findByRole("button", { name: "Sign out" })).toBeInTheDocument();
});

test("StrictMode's double effects exchange the code only once", async () => {
  const { client } = fakeClient(null);
  render(
    <StrictMode>
      <MemoryRouter initialEntries={["/auth/callback?code=abc&state=xyz"]}>
        <AuthProvider client={client}>
          <Where />
        </AuthProvider>
      </MemoryRouter>
    </StrictMode>,
  );
  await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/history?x=1"));
  expect(client.signinCallback).toHaveBeenCalledTimes(1);
});

test("a failed callback shows an error instead of looping", async () => {
  const { client } = fakeClient(null);
  client.signinCallback.mockRejectedValueOnce(new Error("bad state"));
  renderAt("/auth/callback?code=abc&state=forged", client);
  expect(await screen.findByText("Sign-in did not complete.")).toBeInTheDocument();
  expect(client.signinRedirect).not.toHaveBeenCalled();
});

test("returnTo only goes to paths on this site", () => {
  expect(safeReturnTo("/history")).toBe("/history");
  for (const bad of ["https://evil.test", "//evil.test", "/\\evil.test", "", 42, undefined]) {
    expect(safeReturnTo(bad)).toBe("/");
  }
});

test("a signed-in user sees the app, their name and a sign-out button", async () => {
  const user = signedInUser();
  const { client } = fakeClient(user);
  renderAt("/", client);
  expect(await screen.findByRole("link", { name: "History" })).toBeInTheDocument();
  expect(screen.getByText("Alan Analyst")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
  expect(client.signoutRedirect).toHaveBeenCalledWith(user);
  expect(client.signinRedirect).not.toHaveBeenCalled();
});

test("the access token is attached to API calls", async () => {
  const { client } = fakeClient(signedInUser());
  const fetch = mockFetch(on("GET", "/api/v1/evaluations", () => json(200, { evaluations: [] })));
  renderAt("/", client, <p>page</p>);
  await screen.findByText("page");
  await listEvaluations();
  const init = fetch.mock.calls[0]?.[1] as RequestInit;
  expect((init.headers as Record<string, string>).Authorization).toBe(`Bearer ${ACCESS_TOKEN}`);
});

test("a 401 from the API sends the user to sign in again", async () => {
  const { client } = fakeClient(signedInUser());
  mockFetch(on("GET", "/api/v1/evaluations", () => json(401, { detail: "Not authenticated" })));
  renderAt("/history", client, <p>page</p>);
  await screen.findByText("page");
  await expect(listEvaluations()).rejects.toMatchObject({ status: 401 });
  expect(client.signinRedirect).toHaveBeenCalledWith({ returnTo: expect.any(String) });
});

function StepUpButton() {
  const auth = useAuth();
  return (
    <>
      <p data-testid="auth-time">{String(auth?.authTime)}</p>
      <button type="button" onClick={() => auth?.stepUp("/evaluations/e1/report")}>step up</button>
    </>
  );
}

test("step-up signs in again with the token's auth_time known, and returns to the page", async () => {
  const user = signedInUser({
    profile: { sub: "u1", iss: "http://kc", aud: "vendoriq-web", exp: 0, iat: 0, auth_time: 1_700_000_000 },
  });
  const { client } = fakeClient(user);
  renderAt("/evaluations/e1/report", client, <StepUpButton />);
  expect(await screen.findByTestId("auth-time")).toHaveTextContent("1700000000");
  await userEvent.click(screen.getByRole("button", { name: "step up" }));
  await userEvent.click(screen.getByRole("button", { name: "step up" })); // one redirect only
  expect(client.stepUp).toHaveBeenCalledTimes(1);
  expect(client.stepUp).toHaveBeenCalledWith({ returnTo: "/evaluations/e1/report" });
  expect(client.signinRedirect).not.toHaveBeenCalled();
});

test("without auth_time in the profile, authTime is null", async () => {
  const { client } = fakeClient(signedInUser());
  renderAt("/", client, <StepUpButton />);
  expect(await screen.findByTestId("auth-time")).toHaveTextContent("null");
});

test("a session that can't be renewed sends the user to sign in", async () => {
  const { client, loseSession } = fakeClient(signedInUser());
  renderAt("/", client, <p>page</p>);
  await screen.findByText("page");
  loseSession();
  expect(client.signinRedirect).toHaveBeenCalledTimes(1);
});

test("the vendor portal page never asks for sign-in", async () => {
  const { client } = fakeClient(null);
  renderAt("/portal", client, <p>portal page</p>);
  expect(screen.getByText("portal page")).toBeInTheDocument();
  await new Promise((r) => setTimeout(r, 10));
  expect(client.getUser).not.toHaveBeenCalled();
  expect(client.signinRedirect).not.toHaveBeenCalled();
});

// ── Sign out after inactivity (threat note T-2) ─────────────

describe("inactivity sign-out", () => {
  const MINUTE = 60 * 1000;
  const page = <p>Acme's evaluations</p>;

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    localStorage.clear();
  });
  afterEach(() => vi.useRealTimers());

  const wait = (ms: number) => act(() => vi.advanceTimersByTime(ms));

  test("warns after 29 minutes, and Stay signed in keeps the session", async () => {
    const { client } = fakeClient(signedInUser());
    renderAt("/", client, page);
    await screen.findByText("Acme's evaluations");

    await wait(29 * MINUTE);
    const dialog = screen.getByRole("alertdialog");
    expect(dialog).toHaveTextContent("signed out in 60 seconds");

    await userEvent.click(screen.getByRole("button", { name: "Stay signed in" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    await wait(20 * MINUTE);
    expect(screen.getByText("Acme's evaluations")).toBeInTheDocument();
    expect(client.signoutRedirect).not.toHaveBeenCalled();
  });

  test("after 30 minutes it hides the page and ends the Keycloak session", async () => {
    const user = signedInUser();
    const { client } = fakeClient(user);
    renderAt("/", client, page);
    await screen.findByText("Acme's evaluations");

    await wait(30 * MINUTE);
    expect(screen.queryByText("Acme's evaluations")).toBeNull();
    expect(screen.getByText(IDLE_SIGNED_OUT)).toBeInTheDocument();
    expect(client.signoutRedirect).toHaveBeenCalledTimes(1);
    expect(client.signoutRedirect).toHaveBeenCalledWith(user);
  });

  test("the page stays hidden even if the sign-out redirect fails", async () => {
    const { client } = fakeClient(signedInUser());
    client.signoutRedirect.mockRejectedValue(new Error("Keycloak down"));
    renderAt("/", client, page);
    await screen.findByText("Acme's evaluations");

    await wait(30 * MINUTE);
    expect(screen.queryByText("Acme's evaluations")).toBeNull();
    expect(screen.getByRole("button", { name: "Sign in again" })).toBeInTheDocument();
  });

  test("the vendor portal has no sign-in, so nothing times out", async () => {
    const { client } = fakeClient(null);
    renderAt("/portal", client, <p>Upload your documents</p>);
    await wait(45 * MINUTE);
    expect(screen.getByText("Upload your documents")).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(client.signoutRedirect).not.toHaveBeenCalled();
  });
});
