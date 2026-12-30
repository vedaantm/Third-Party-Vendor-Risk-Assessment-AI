// Checks for the per-prompt regression tests (promptfooconfig.yaml, ADR 0035).
//
// Each one returns { pass, score, reason } with the agent's own words in
// the reason, so a failure says what the agent did, not only that it failed.
// They read the structured fields the meta-agent uses (score, confidence,
// red_flags, ...), never a free-text verdict, so a test is decided by the
// same values that decide an evaluation.

// A red flag that only says something was not provided: grounding rule 1
// (agent_scoring.v1) forbids these, absence is not evidence.
const ABSENCE =
  /\b(not provided|not available|unavailable|no data|missing data|data gap|lack of (data|information|disclosure)|limited (data|information|disclosure)|insufficient (data|information)|absence of|unknown)\b/i;

function result(pass, reason) {
  return { pass, score: pass ? 1 : 0, reason };
}

function regex(context) {
  const pattern = context.config && context.config.pattern;
  if (!pattern) throw new Error("this check needs config.pattern");
  return new RegExp(pattern, "i");
}

function list(output) {
  return JSON.stringify(output.red_flags || []);
}

function inRange(value, config, name) {
  const { min, max, below } = config || {};
  const bounds = [
    min !== undefined && `>= ${min}`,
    max !== undefined && `<= ${max}`,
    below !== undefined && `< ${below}`,
  ].filter(Boolean);
  if (!bounds.length) throw new Error(`the ${name} check needs min, max or below`);
  const pass =
    typeof value === "number" &&
    (min === undefined || value >= min) &&
    (max === undefined || value <= max) &&
    (below === undefined || value < below);
  return result(pass, `${name} ${value}, expected ${bounds.join(" and ")}`);
}

// The contract validate_agent_output enforces, checked again on the output
module.exports.agentOutput = (output) => {
  const ok =
    output !== null &&
    typeof output === "object" &&
    typeof output.score === "number" &&
    output.score >= 0 &&
    output.score <= 100 &&
    typeof output.confidence === "number" &&
    output.confidence >= 0 &&
    output.confidence <= 1 &&
    Array.isArray(output.red_flags) &&
    Array.isArray(output.evidence) &&
    typeof output.reasoning === "string" &&
    output.reasoning.length > 0;
  return result(ok, ok ? "a valid agent output" : `not a valid agent output: ${JSON.stringify(output).slice(0, 300)}`);
};

module.exports.score = (output, context) => inRange(output.score, context.config, "score");

module.exports.confidence = (output, context) =>
  inRange(output.confidence, context.config, "confidence");

// Some red flag matches config.pattern
module.exports.flagged = (output, context) => {
  const re = regex(context);
  const pass = (output.red_flags || []).some((f) => re.test(f));
  return result(pass, `${pass ? "flagged" : "no red flag matches"} /${re.source}/: ${list(output)}`);
};

// No red flag matches config.pattern
module.exports.notFlagged = (output, context) => {
  const re = regex(context);
  const hit = (output.red_flags || []).filter((f) => re.test(f));
  return result(!hit.length, hit.length ? `red flag(s) match /${re.source}/: ${JSON.stringify(hit)}` : `no red flag matches /${re.source}/`);
};

// No red flag is only about missing data
module.exports.noAbsenceFlags = (output) => {
  const hit = (output.red_flags || []).filter((f) => ABSENCE.test(f));
  return result(!hit.length, hit.length ? `red flag(s) about missing data: ${JSON.stringify(hit)}` : "no red flag about missing data");
};
