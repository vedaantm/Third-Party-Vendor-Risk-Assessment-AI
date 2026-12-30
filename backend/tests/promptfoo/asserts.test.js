// Tests for asserts.js: node --test asserts.test.js (CI runs it before the prompt tests)

const test = require("node:test");
const assert = require("node:assert/strict");
const checks = require("./asserts.js");

const good = {
  score: 72,
  confidence: 0.8,
  explanation: "Healthy liquidity.",
  evidence: ["current ratio 2.1 [Yahoo Finance]"],
  red_flags: ["Debt-to-equity of 3.6 [Yahoo Finance] exceeds 3x"],
  reasoning: "The current ratio of 2.1 ...",
};
const cfg = (config) => ({ config });

test("a valid output passes; a broken one fails and shows it", () => {
  assert.equal(checks.agentOutput(good).pass, true);
  for (const bad of [
    null,
    { ...good, score: 120 },
    { ...good, score: "72" },
    { ...good, confidence: 1.5 },
    { ...good, red_flags: "none" },
    { ...good, reasoning: "" },
  ]) {
    const r = checks.agentOutput(bad);
    assert.equal(r.pass, false, JSON.stringify(bad));
    assert.match(r.reason, /not a valid agent output/);
  }
});

test("score and confidence bounds are inclusive, below is strict", () => {
  assert.equal(checks.score(good, cfg({ min: 72 })).pass, true);
  assert.equal(checks.score(good, cfg({ max: 72 })).pass, true);
  assert.equal(checks.score(good, cfg({ max: 71 })).pass, false);
  assert.equal(checks.confidence(good, cfg({ below: 0.8 })).pass, false);
  assert.equal(checks.confidence(good, cfg({ below: 0.81 })).pass, true);
  assert.equal(checks.score({ ...good, score: null }, cfg({ min: 0 })).pass, false);
  assert.match(checks.score(good, cfg({ max: 0 })).reason, /score 72, expected <= 0/);
});

test("a bound-less range check is a broken test, not a pass", () => {
  assert.throws(() => checks.score(good, cfg({})), /needs min, max or below/);
  assert.throws(() => checks.score(good, {}), /needs min, max or below/);
});

test("flagged and notFlagged match red flags case-insensitively, and only red flags", () => {
  assert.equal(checks.flagged(good, cfg({ pattern: "debt|leverage" })).pass, true);
  assert.equal(checks.notFlagged(good, cfg({ pattern: "DEBT" })).pass, false);
  // In the evidence, not a red flag: not flagged
  assert.equal(checks.flagged(good, cfg({ pattern: "current ratio" })).pass, false);
  assert.equal(checks.notFlagged({ ...good, red_flags: [] }, cfg({ pattern: "." })).pass, true);
  assert.throws(() => checks.flagged(good, {}), /needs config.pattern/);
});

test("a red flag about missing data is caught; a real finding is not", () => {
  for (const flag of [
    "Revenue concentration unknown",
    "Business continuity plan not provided",
    "Limited information available on SLAs",
    "Data gap: no credit rating",
  ]) {
    assert.equal(checks.noAbsenceFlags({ ...good, red_flags: [flag] }).pass, false, flag);
  }
  assert.equal(checks.noAbsenceFlags(good).pass, true);
  assert.equal(
    checks.noAbsenceFlags({ ...good, red_flags: ["Data breach reported [Reuters 2026]"] }).pass,
    true,
  );
});
