import { UserManager } from "oidc-client-ts";
import { createAuthClient } from "./oidc";

afterEach(() => vi.restoreAllMocks());

test("step-up asks Keycloak for the password even with a live session", async () => {
  const redirect = vi.spyOn(UserManager.prototype, "signinRedirect").mockResolvedValue();
  await createAuthClient("http://localhost:5173").stepUp({ returnTo: "/evaluations/e1/report" });
  expect(redirect).toHaveBeenCalledWith({ state: { returnTo: "/evaluations/e1/report" }, prompt: "login" });
});

test("ordinary sign-in doesn't force the password prompt", async () => {
  const redirect = vi.spyOn(UserManager.prototype, "signinRedirect").mockResolvedValue();
  await createAuthClient("http://localhost:5173").signinRedirect({ returnTo: "/" });
  expect(redirect).toHaveBeenCalledWith({ state: { returnTo: "/" } });
});
