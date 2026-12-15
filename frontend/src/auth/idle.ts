/**
 * Sign out after inactivity (threat note T-2, docs/security/threat-model.md).
 *
 * Silent token renewal keeps the Keycloak session alive while a tab is
 * open, used or not, so Keycloak's own 30-minute idle timeout only catches
 * closed tabs. This tracks real activity instead: no pointer, key, wheel,
 * scroll or touch in any VendorIQ tab for IDLE_TIMEOUT_MS, and the app signs
 * out. WARNING_MS before that it warns, so a reader can stay.
 *
 * - Every VendorIQ tab shares one last-activity time (localStorage; just a
 *   timestamp), so working in one tab keeps the others signed in. The
 *   Keycloak session is shared by all tabs, so signing out ends them all.
 * - The deadline is checked every second against the clock, not with one
 *   long timer, and again when the tab becomes visible: a machine
 *   that slept past the deadline signs out as soon as it wakes.
 */

export const IDLE_TIMEOUT_MS = 30 * 60 * 1000;
export const WARNING_MS = 60 * 1000;
export const CHECK_INTERVAL_MS = 1000;
/** Pointer moves come in floods; record at most one per this long. */
export const ACTIVITY_WRITE_MS = 5 * 1000;
export const LAST_ACTIVITY_KEY = "vendoriq.lastActivity";

export const ACTIVITY_EVENTS = [
  "pointerdown",
  "pointermove",
  "keydown",
  "wheel",
  "scroll",
  "touchstart",
] as const;

export type IdleState = { kind: "active" } | { kind: "warning"; secondsLeft: number } | { kind: "timed-out" };

export interface IdleOptions {
  onChange(state: IdleState): void;
  timeoutMs?: number;
  warningMs?: number;
  now?: () => number;
  storage?: Storage;
  target?: Window;
}

export interface IdleTracker {
  /** Count as activity now, e.g. "Stay signed in". */
  touch(): void;
  stop(): void;
}

function readShared(storage: Storage): number {
  const raw = Number(storage.getItem(LAST_ACTIVITY_KEY));
  return Number.isFinite(raw) ? raw : 0;
}

export function startIdleTracker({
  onChange,
  timeoutMs = IDLE_TIMEOUT_MS,
  warningMs = WARNING_MS,
  now = Date.now,
  storage = window.localStorage,
  target = window,
}: IdleOptions): IdleTracker {
  let last = now();
  let lastWrite = 0;
  let current: IdleState["kind"] = "active";
  let lastSeconds = -1;

  const write = (at: number) => {
    lastWrite = at;
    try {
      storage.setItem(LAST_ACTIVITY_KEY, String(at));
    } catch {
      // Storage full or blocked: this tab still tracks its own activity
    }
  };

  const check = () => {
    if (current === "timed-out") return;
    // The latest activity in any tab
    last = Math.max(last, readShared(storage));
    const idle = now() - last;
    if (idle >= timeoutMs) {
      current = "timed-out";
      onChange({ kind: "timed-out" });
      stop();
    } else if (idle >= timeoutMs - warningMs) {
      const secondsLeft = Math.ceil((timeoutMs - idle) / 1000);
      if (current !== "warning" || secondsLeft !== lastSeconds) {
        current = "warning";
        lastSeconds = secondsLeft;
        onChange({ kind: "warning", secondsLeft });
      }
    } else if (current !== "active") {
      current = "active";
      lastSeconds = -1;
      onChange({ kind: "active" });
    }
  };

  const activity = () => {
    if (current === "timed-out") return;
    const at = now();
    last = at;
    // During the warning, any activity counts at once; otherwise throttle
    if (current === "warning" || at - lastWrite >= ACTIVITY_WRITE_MS) write(at);
    if (current === "warning") check();
  };

  const onStorage = (event: StorageEvent) => {
    if (event.key === LAST_ACTIVITY_KEY) check();
  };
  const onVisible = () => {
    if (document.visibilityState === "visible") check();
  };

  write(last);
  for (const name of ACTIVITY_EVENTS) target.addEventListener(name, activity, { passive: true, capture: true });
  target.addEventListener("storage", onStorage);
  document.addEventListener("visibilitychange", onVisible);
  // Once a second: cheap (a clock and one storage read), and the countdown moves
  const interval = setInterval(check, CHECK_INTERVAL_MS);

  function stop() {
    clearInterval(interval);
    for (const name of ACTIVITY_EVENTS) target.removeEventListener(name, activity, { capture: true });
    target.removeEventListener("storage", onStorage);
    document.removeEventListener("visibilitychange", onVisible);
  }

  return {
    touch() {
      const at = now();
      last = at;
      write(at);
      check();
    },
    stop,
  };
}
