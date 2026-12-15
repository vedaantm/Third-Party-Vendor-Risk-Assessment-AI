import { UserManager, WebStorageStateStore, type User } from "oidc-client-ts";

/**
 * Sign-in against Keycloak's vendoriq realm (ADR 0006, ADR 0008):
 * authorization code + PKCE (S256), the only flow the vendoriq-web client
 * allows. oidc-client-ts uses PKCE for the code flow by default.
 *
 * Tokens live in sessionStorage (per tab, gone when it closes), never in
 * localStorage or cookies. The access token lasts 5 minutes and is renewed
 * in the background with the refresh token before it expires.
 */

export const OIDC_AUTHORITY = (
  import.meta.env.VITE_OIDC_AUTHORITY ?? "http://localhost:8080/realms/vendoriq"
).replace(/\/$/, "");
export const OIDC_CLIENT_ID = import.meta.env.VITE_OIDC_CLIENT_ID ?? "vendoriq-web";
export const CALLBACK_PATH = "/auth/callback";

/** Pages that never ask for sign-in: the vendor portal uses its invite (ADR 0005). */
export function isPublicPath(pathname: string): boolean {
  return pathname === "/portal" || pathname.startsWith("/portal/");
}

/** Where to come back to after sign-in. */
export interface SignInState {
  returnTo: string;
}

/** The part of oidc-client-ts the app uses, so tests can supply their own. */
export interface AuthClient {
  getUser(): Promise<User | null>;
  signinRedirect(state: SignInState): Promise<void>;
  /** Sign in again even with a live session (step-up, ADR 0014). */
  stepUp(state: SignInState): Promise<void>;
  signinCallback(): Promise<User>;
  signoutRedirect(user: User | null): Promise<void>;
  /** Called when the session can't be kept (renewal failed, token expired). */
  onSessionLost(callback: () => void): () => void;
}

export function createAuthClient(origin: string = window.location.origin): AuthClient {
  const manager = new UserManager({
    authority: OIDC_AUTHORITY,
    client_id: OIDC_CLIENT_ID,
    redirect_uri: `${origin}${CALLBACK_PATH}`,
    post_logout_redirect_uri: `${origin}/`,
    response_type: "code",
    scope: "openid profile", // no offline_access: no long-lived offline tokens
    automaticSilentRenew: true, // refresh token, before the access token expires
    userStore: new WebStorageStateStore({ store: window.sessionStorage }),
  });
  return {
    getUser: () => manager.getUser(),
    signinRedirect: (state) => manager.signinRedirect({ state }),
    // prompt=login: Keycloak asks for the password even with a live SSO
    // session, and the new tokens carry a fresh auth_time
    stepUp: (state) => manager.signinRedirect({ state, prompt: "login" }),
    signinCallback: () => manager.signinRedirectCallback(),
    signoutRedirect: (user) =>
      manager.signoutRedirect(user?.id_token ? { id_token_hint: user.id_token } : undefined),
    onSessionLost(callback) {
      manager.events.addAccessTokenExpired(callback);
      manager.events.addSilentRenewError(callback);
      return () => {
        manager.events.removeAccessTokenExpired(callback);
        manager.events.removeSilentRenewError(callback);
      };
    },
  };
}
