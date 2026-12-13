import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import type { User } from "oidc-client-ts";
import { setAuthHooks } from "../api/client";
import { CALLBACK_PATH, isPublicPath, type AuthClient, type SignInState } from "./oidc";

export interface Auth {
  /** Display name of the signed-in user. */
  name: string;
  signOut(): void;
}

export const AuthContext = createContext<Auth | null>(null);

/** The signed-in user; null on public pages such as the vendor portal. */
export function useAuth(): Auth | null {
  return useContext(AuthContext);
}

/** Only same-site paths: a crafted state can't send the browser elsewhere. */
export function safeReturnTo(value: unknown): string {
  return typeof value === "string" && value.startsWith("/") && !value.startsWith("//") && !value.startsWith("/\\")
    ? value
    : "/";
}

type Status = { kind: "loading" } | { kind: "signed-in"; user: User } | { kind: "error"; message: string };

/**
 * Every page except the public ones (the vendor portal) needs a signed-in
 * user: without one the browser goes to Keycloak's sign-in, and comes back
 * to CALLBACK_PATH and then to the page it started on.
 */
export function AuthProvider({ client, children }: { client: AuthClient; children: ReactNode }) {
  const location = useLocation();
  const navigate = useNavigate();
  const [status, setStatus] = useState<Status>({ kind: "loading" });
  const redirecting = useRef(false);
  // The code in the callback URL can be exchanged once; StrictMode runs
  // effects twice, so both runs share one exchange.
  const callback = useRef<Promise<User> | null>(null);
  const publicPage = isPublicPath(location.pathname);
  const here = `${location.pathname}${location.search}`;

  const signIn = useMemo(
    () => (returnTo: string) => {
      if (redirecting.current) return;
      redirecting.current = true;
      const state: SignInState = { returnTo };
      client.signinRedirect(state).catch(() => {
        redirecting.current = false;
        setStatus({ kind: "error", message: "Could not reach the sign-in service." });
      });
    },
    [client],
  );

  useEffect(() => {
    setAuthHooks({
      accessToken: async () => {
        const user = await client.getUser();
        return user && !user.expired ? user.access_token : null;
      },
      // The API refused the token: sign in again and come back here
      onUnauthorized: () => signIn(`${window.location.pathname}${window.location.search}`),
    });
    return client.onSessionLost(() => signIn(`${window.location.pathname}${window.location.search}`));
  }, [client, signIn]);

  useEffect(() => {
    if (publicPage) return;
    let cancelled = false;
    (async () => {
      if (location.pathname === CALLBACK_PATH) {
        try {
          callback.current ??= client.signinCallback();
          const user = await callback.current;
          if (cancelled) return;
          setStatus({ kind: "signed-in", user });
          navigate(safeReturnTo((user.state as SignInState | undefined)?.returnTo), { replace: true });
        } catch {
          if (!cancelled) setStatus({ kind: "error", message: "Sign-in did not complete." });
        }
        return;
      }
      const user = await client.getUser();
      if (cancelled) return;
      if (user && !user.expired) setStatus({ kind: "signed-in", user });
      else signIn(here);
    })();
    return () => {
      cancelled = true;
    };
    // Only on entering the app or the callback, not on every navigation
  }, [client, publicPage, location.pathname === CALLBACK_PATH]);

  if (publicPage) return <>{children}</>;
  if (status.kind === "error") {
    return (
      <div className="mx-auto max-w-md px-4 py-16 text-center">
        <p className="text-slate-700">{status.message}</p>
        <button
          type="button"
          className="mt-4 rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white"
          onClick={() => {
            redirecting.current = false;
            signIn("/");
          }}
        >
          Sign in again
        </button>
      </div>
    );
  }
  if (status.kind === "loading" || location.pathname === CALLBACK_PATH) {
    return <p className="px-4 py-16 text-center text-slate-600">Signing in…</p>;
  }

  const user = status.user;
  const auth: Auth = {
    name: user.profile.name ?? user.profile.preferred_username ?? "Signed in",
    signOut: () => void client.signoutRedirect(user),
  };
  return <AuthContext.Provider value={auth}>{children}</AuthContext.Provider>;
}
