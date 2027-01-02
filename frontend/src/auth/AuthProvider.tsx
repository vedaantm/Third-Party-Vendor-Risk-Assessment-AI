import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import type { User } from "oidc-client-ts";
import { setAuthHooks } from "../api/client";
import { LogoMark, Spinner } from "../components/Icons";
import { IDLE_TIMEOUT_MS, startIdleTracker, type IdleState, type IdleTracker } from "./idle";
import { CALLBACK_PATH, isPublicPath, type AuthClient, type SignInState } from "./oidc";

export const IDLE_SIGNED_OUT = `You were signed out after ${IDLE_TIMEOUT_MS / 60000} minutes without activity.`;

export interface Auth {
  /** Display name of the signed-in user. */
  name: string;
  /** When the user last entered their password (seconds since 1970), if known. */
  authTime: number | null;
  /** Sign in again, then come back to returnTo (step-up, ADR 0014). */
  stepUp(returnTo: string): void;
  signOut(): void;
}

export const AuthContext = createContext<Auth | null>(null);

/**
 * The sign-in client itself, on every page: the vendor portal is public,
 * but a vendor contact signs in there with it (ADR 0052).
 */
export const AuthClientContext = createContext<AuthClient | null>(null);

export function useAuthClient(): AuthClient | null {
  return useContext(AuthClientContext);
}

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

  const stepUp = useMemo(
    () => (returnTo: string) => {
      if (redirecting.current) return;
      redirecting.current = true;
      client.stepUp({ returnTo }).catch(() => {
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

  // Sign out after inactivity (threat note T-2): only while signed in
  const [idle, setIdle] = useState<IdleState>({ kind: "active" });
  const tracker = useRef<IdleTracker | null>(null);
  const signedInUser = status.kind === "signed-in" ? status.user : null;
  useEffect(() => {
    if (publicPage || !signedInUser) return;
    tracker.current = startIdleTracker({
      onChange: (state) => {
        setIdle(state);
        if (state.kind !== "timed-out") return;
        // Hide the app first, so nothing stays on screen if the redirect fails
        setStatus({ kind: "error", message: IDLE_SIGNED_OUT });
        // Ends the Keycloak session too, not just this tab's tokens
        client.signoutRedirect(signedInUser).catch(() => {});
      },
    });
    return () => {
      tracker.current?.stop();
      tracker.current = null;
      setIdle({ kind: "active" });
    };
  }, [client, publicPage, signedInUser]);

  if (publicPage) return <AuthClientContext.Provider value={client}>{children}</AuthClientContext.Provider>;
  if (status.kind === "error") {
    return (
      <AuthScreen>
        <p className="text-sm text-gray-1000">{status.message}</p>
        <button
          type="button"
          className="btn-primary mt-6 w-full"
          onClick={() => {
            redirecting.current = false;
            signIn("/");
          }}
        >
          Sign in again
        </button>
      </AuthScreen>
    );
  }
  if (status.kind === "loading" || location.pathname === CALLBACK_PATH) {
    return (
      <AuthScreen>
        <p className="flex items-center justify-center gap-2 text-sm text-gray-900">
          <Spinner />
          Signing in…
        </p>
      </AuthScreen>
    );
  }

  const user = status.user;
  const auth: Auth = {
    name: user.profile.name ?? user.profile.preferred_username ?? "Signed in",
    authTime: typeof user.profile.auth_time === "number" ? user.profile.auth_time : null,
    stepUp,
    signOut: () => void client.signoutRedirect(user),
  };
  return (
    <AuthContext.Provider value={auth}>
      <AuthClientContext.Provider value={client}>{children}</AuthClientContext.Provider>
      {idle.kind === "warning" && (
        <IdleWarning secondsLeft={idle.secondsLeft} onStay={() => tracker.current?.touch()} />
      )}
    </AuthContext.Provider>
  );
}

/** Centred panel for the moments before the app shows: signing in, or a sign-in error. */
function AuthScreen({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen items-center justify-center bg-background-200 px-4">
      <div className="w-full max-w-sm rounded-lg border border-gray-400 bg-background-100 p-8 text-center shadow-surface">
        <div className="mb-6 flex items-center justify-center gap-2 text-[15px] font-semibold tracking-tight text-gray-1000">
          <LogoMark />
          VendorIQ
        </div>
        {children}
      </div>
    </div>
  );
}

function IdleWarning({ secondsLeft, onStay }: { secondsLeft: number; onStay: () => void }) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-gray-1000/40 px-4 backdrop-blur-[2px]">
      <div
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="idle-title"
        aria-describedby="idle-body"
        className="w-full max-w-sm rounded-lg border border-gray-400 bg-background-100 p-6 shadow-modal"
      >
        <h2 id="idle-title" className="text-lg font-semibold tracking-tight text-gray-1000">
          Still there?
        </h2>
        <p id="idle-body" className="mt-2 text-sm text-gray-900">
          You'll be signed out in {secondsLeft} {secondsLeft === 1 ? "second" : "seconds"} because there
          has been no activity.
        </p>
        <button
          type="button"
          autoFocus
          className="btn-primary mt-6 w-full"
          onClick={onStay}
        >
          Stay signed in
        </button>
      </div>
    </div>
  );
}
