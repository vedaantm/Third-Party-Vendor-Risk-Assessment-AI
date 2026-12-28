# ADR 0033: A faithfulness judge, validated against a person before it counts

- **Status:** accepted
- **Date:** 2026-12-27
- **Phase:** 2, item 6 (faithfulness judge)
- **Builds on:** ADR 0022 (replay), ADR 0026 (response cache), ADR 0027
  (metrics), ADR 0029 (prompt registry), ADR 0032 (kappa)

## Context

The eval metrics so far check what the system *decided*: the
recommendation, the certifications, the sanctions screen. None of them
checks what the agents *say*. A reader sees each agent's reasoning, its
explanation and its red flags. If an agent cites a net margin it was
never given, or a certification the data shows as absent, the decision
can still be right and the report still misleads. The plan asks for an
LLM-as-judge that checks each agent's reasoning against the data it was
given, validated against 30 examples labelled by a person, with its
agreement rate reported, before anyone trusts it.

Three facts shaped the design.

- **What the agent was shown was not reconstructible.** The analysis
  request was built inside `BaseAgent._get_reasoning`, and the reputation
  runner added the vendor's news to its own input while it ran. A judge
  that rebuilt "the data" its own way would judge the agent against
  something it never saw.
- **This account's free tier is small.** The judge model allows 100
  requests, 8,000 tokens a minute and 200,000 tokens a day (read from
  Groq's headers and refusals). One judgment costs up to 9,000 tokens
  at medium reasoning effort, about 3,500 at low. 100 cases with 5
  agents each is 500 judgments.
- **An LLM judge has its own errors.** It can wave through a statement it
  never checked, or invent the evidence for one. Its numbers mean nothing
  until they are compared with a person's.

## Decision

`backend/tests/eval/faithfulness.py`, the prompt
`app/prompts/faithfulness_judge.v1.md`, and three `make` targets.

1. **The judge reads exactly what the agent read.** Two pure functions,
   used by the agents themselves, build each agent's input:
   `pipeline.agent_inputs` (the domain data, with the RAG context and,
   for reputation, the news) and `base_agent.analysis_prompt` (the
   request text). The reputation runner no longer changes its input; the
   pipeline adds the news in the same place, so every request is byte for
   byte what it was. Three checks show that: the pinned request hashes in
   `test_agents.py` are unchanged; a test replays a case through the real
   pipeline and compares the judge's rebuilt input with what the model
   received; and the 55 analysis requests of the 11 runs on disk were
   rebuilt from their run records and all 55 matched the requests stored
   in the response cache.
2. **Code splits the statements; the model judges them.** The reasoning
   and explanation are split into sentences (aware of abbreviations,
   decimals and brackets), and each red flag is one statement. The
   person and the judge label the same numbered statements, so their
   labels pair one to one, and a change in the model's phrasing cannot
   change what is counted.
3. **Three verdicts, and the judge must quote.** Each statement is
   *supported* (every fact is in the input or follows from it),
   *unsupported* (it asserts something the input does not contain) or
   *contradicted* (the input says otherwise). The judge copies the input
   that shows its verdict. Code then checks the quote, as the
   certification judge's quotes are checked (ADR 0020): a "supported" or
   "contradicted" whose evidence is not in the input, word for word,
   becomes "unsupported". A statement the judge leaves out, or gives an
   unknown verdict, is "unjudged": it is never counted as supported, and
   it counts as a disagreement when the judge is validated.
4. **Not the agents' model.** The judge is `openai/gpt-oss-20b`. The
   agents run on `gpt-oss-120b`, and a model grading its own answers is
   lenient with them; it would also take the agents' daily requests.
   `qwen3.8-27b` may not answer with more than 1,000 tokens on this
   account, too few for 15 verdicts. There is no fallback model: a
   faithfulness number is only comparable when one judge gave all of it.
   If the validation shows the 20b model is not good enough, the next
   judge is a new version, validated again.
5. **Sized for the free tier, at low reasoning effort.** The first run
   used medium effort: 10 of 14 answers spent the whole 3,500-token budget
   on hidden reasoning and came back empty, and the ones that finished
   used 2,600 to 6,000 tokens. A medium answer cannot fit the 8,000 tokens
   a minute beside a 3,000-token input, so the judge answers at low effort
   from the first call (500 to 1,400 tokens an answer; about 3,500 tokens
   and 55 judgments a day). It never switches effort part way: that would
   be two judges in one measurement. The effort and budget are part of the
   judge's identity, so a judgment or validation made with others does not
   count. An unreadable answer is not asked again (it would be the same
   request): its statements stay unjudged. A per-minute limit is waited
   out; a daily one stops the run with exit status 75, "try again later".
   Every answer goes through the response cache (ADR 0026) and each
   case's verdicts are written as soon as they exist, so a long run
   resumes where it stopped and pays for each answer once.
6. **Verdicts sit next to the run, tied to it.** `make eval-judge`
   writes `<run>/faithfulness/<case>.json`. Each agent's entry carries
   the hash of the output it judged, and the file names the judge (model,
   prompt and its hash, statement method). A judgment that no longer
   matches its run record or the current judge is not counted, and is
   judged again on the next run.
7. **Validated against a person before it gates.** `make judge-sheet`
   draws 30 agent outputs: 6 per agent, each agent's from different
   cases, taken in turn from APPROVE, REVIEW and REJECT cases, preferring
   cases no other agent has used, by a seeded draw. It writes the inputs
   and statements to read (`sheet.md`), a blank `labels.csv` and the
   frozen examples (`examples.json`). The sheet shows no judge verdicts.
   `make judge-agreement` judges those examples and compares:
   - agreement on "supported or not", with Cohen's kappa. Its 95%
     interval comes from resampling whole outputs (2,000 rounds), not from
     Cohen's standard error: the statements of one answer are not
     independent, and treating them as if they were makes the interval
     too narrow;
   - the three-way kappa and the confusion matrix;
   - of the statements the person flags, the share the judge flags too
     (the error that matters: a made-up claim passed as supported), and
     the reverse;
   - whole outputs: faithful or not, the same verdict.

   The judge is validated when a person labelled every statement (the
   command must be told who labelled: a model's labels are reported but
   never validate, since they measure two models agreeing), kappa is at
   least 0.60, at least 5 statements are flagged by the person, and the
   judge catches at least 80% of them. The result is written to
   `validation.json` with the judge's identity and the examples' hash; it
   no longer applies when either changes.
8. **Reported always, gating only when validated.** `eval-metrics`
   reports the mean share of supported statements per output and the
   share of outputs with a contradicted statement, and says whether the
   judge is validated. Until it is, the faithfulness gate is listed as
   not measured. Once it is, a change whose faithfulness is more than 3
   points below the base fails, like accuracy.

## Consequences

- A faithfulness number exists for every judged run, and it says plainly
  whether anyone has checked the judge. Nothing gates on it yet: the 30
  examples need a person's labels first (about 270 statements, a few
  hours).
- Judging all 100 cases takes about ten days of the free tier's daily
  tokens. Replays from the cache cost nothing after that. The smoke set
  of item 9 is small enough to judge in a day.
- The evidence check makes the judge strict: a correct statement whose
  evidence the judge paraphrased counts as unsupported. The validation
  measures that cost; if it turns the judge's flags into false alarms,
  the fix is a new prompt or method version, validated again.
- Not covered: whether a cited source in brackets is the right one (the
  judge is told to judge the fact, not the citation), the scoring step's
  `evidence` list, and the meta-agent's final explanation. Each is a
  further statement type, to add as a new method version.
- The judge's prompt is locked like every other prompt (ADR 0029). It
  is not an agent prompt, so `PROMPT_HASH` and every agent request are
  unchanged.
