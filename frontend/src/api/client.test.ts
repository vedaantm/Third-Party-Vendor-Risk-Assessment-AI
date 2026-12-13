import { json, mockFetch } from "../test/fetchMock";
import { isPortalPath, listEvaluations, setAuthHooks } from "./client";

function sentHeaders(fetch: ReturnType<typeof mockFetch>, call = 0) {
  return (fetch.mock.calls[call]?.[1] as RequestInit).headers as Record<string, string>;
}

const anything = () => json(200, { evaluations: [] });

afterEach(() => {
  setAuthHooks({ accessToken: async () => null, onUnauthorized: () => {} });
  vi.unstubAllGlobals();
});

test("every API call carries the current access token", async () => {
  let token = "first";
  setAuthHooks({ accessToken: async () => token, onUnauthorized: () => {} });
  const fetch = mockFetch(anything);
  await listEvaluations();
  token = "renewed"; // silently refreshed between calls
  await listEvaluations();
  expect(sentHeaders(fetch, 0).Authorization).toBe("Bearer first");
  expect(sentHeaders(fetch, 1).Authorization).toBe("Bearer renewed");
});

test("without a token no Authorization header is sent", async () => {
  const fetch = mockFetch(anything);
  await listEvaluations();
  expect(sentHeaders(fetch)).not.toHaveProperty("Authorization");
});

test("portal paths never get the user's token", () => {
  expect(isPortalPath("/portal")).toBe(true);
  expect(isPortalPath("/portal/documents")).toBe(true);
  expect(isPortalPath("/portal?x=1")).toBe(true);
  expect(isPortalPath("/portals")).toBe(false);
  expect(isPortalPath("/evaluations")).toBe(false);
});

test("a 401 calls the unauthorized hook", async () => {
  const onUnauthorized = vi.fn();
  setAuthHooks({ accessToken: async () => "expired", onUnauthorized });
  mockFetch(() => json(401, { detail: "Not authenticated" }));
  await expect(listEvaluations()).rejects.toMatchObject({ status: 401 });
  expect(onUnauthorized).toHaveBeenCalledTimes(1);
});
