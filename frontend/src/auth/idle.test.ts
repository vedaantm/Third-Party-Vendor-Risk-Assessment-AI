import { IDLE_TIMEOUT_MS, LAST_ACTIVITY_KEY, WARNING_MS, startIdleTracker, type IdleState } from "./idle";

const MINUTE = 60 * 1000;

function track() {
  const states: IdleState[] = [];
  const tracker = startIdleTracker({ onChange: (s) => states.push(s) });
  return { states, tracker, last: () => states[states.length - 1] };
}

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
});
afterEach(() => vi.useRealTimers());

test("warns a minute before the timeout, then times out", () => {
  const { states, last, tracker } = track();
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS - WARNING_MS - 1000);
  expect(states).toEqual([]);
  vi.advanceTimersByTime(1000);
  expect(last()).toEqual({ kind: "warning", secondsLeft: 60 });
  vi.advanceTimersByTime(30 * 1000);
  expect(last()).toEqual({ kind: "warning", secondsLeft: 30 });
  vi.advanceTimersByTime(30 * 1000);
  expect(last()).toEqual({ kind: "timed-out" });
  tracker.stop();
});

test("times out once, and stops listening", () => {
  const { states } = track();
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS + 5 * MINUTE);
  expect(states.filter((s) => s.kind === "timed-out")).toHaveLength(1);
  window.dispatchEvent(new Event("keydown"));
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS);
  expect(states.filter((s) => s.kind === "timed-out")).toHaveLength(1);
});

test.each(["pointerdown", "pointermove", "keydown", "wheel", "scroll", "touchstart"])(
  "%s counts as activity",
  (name) => {
    const { states, tracker } = track();
    vi.advanceTimersByTime(20 * MINUTE);
    window.dispatchEvent(new Event(name));
    vi.advanceTimersByTime(20 * MINUTE); // 40 minutes in, 20 since the activity
    expect(states).toEqual([]);
    tracker.stop();
  },
);

test("activity during the warning clears it at once", () => {
  const { last, tracker } = track();
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS - 30 * 1000);
  expect(last()?.kind).toBe("warning");
  window.dispatchEvent(new Event("pointermove"));
  expect(last()).toEqual({ kind: "active" });
  tracker.stop();
});

test("touch() is 'Stay signed in'", () => {
  const { last, tracker } = track();
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS - 10 * 1000);
  tracker.touch();
  expect(last()).toEqual({ kind: "active" });
  vi.advanceTimersByTime(IDLE_TIMEOUT_MS - WARNING_MS - 1000);
  expect(last()).toEqual({ kind: "active" });
  tracker.stop();
});

test("activity in another tab keeps this one signed in", () => {
  const { states, tracker } = track();
  vi.advanceTimersByTime(25 * MINUTE);
  // Another tab writes its activity time; this tab sees it on its next check
  localStorage.setItem(LAST_ACTIVITY_KEY, String(Date.now()));
  vi.advanceTimersByTime(25 * MINUTE);
  expect(states).toEqual([]);
  tracker.stop();
});

test("activity here is shared with other tabs", () => {
  const { tracker } = track();
  vi.advanceTimersByTime(10 * MINUTE);
  window.dispatchEvent(new Event("keydown"));
  expect(Number(localStorage.getItem(LAST_ACTIVITY_KEY))).toBe(Date.now());
  tracker.stop();
});

test("a machine that slept past the deadline signs out as soon as it wakes", () => {
  const { last, tracker } = track();
  // Asleep: the clock jumps, no timers ran
  vi.setSystemTime(Date.now() + IDLE_TIMEOUT_MS + MINUTE);
  Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
  document.dispatchEvent(new Event("visibilitychange"));
  expect(last()).toEqual({ kind: "timed-out" });
  tracker.stop();
});

test("garbage in the shared time is ignored", () => {
  localStorage.setItem(LAST_ACTIVITY_KEY, "not-a-number");
  const { states, tracker } = track();
  vi.advanceTimersByTime(10 * MINUTE);
  expect(states).toEqual([]);
  tracker.stop();
});
