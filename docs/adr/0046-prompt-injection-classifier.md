# ADR 0046: A prompt-injection classifier on outside text

- **Status:** accepted
- **Date:** 2027-01-01
- **Phase:** 3, item 3 (injection classifier)
- **Builds on:** ADR 0044 (clean outside text), 0045 (fence it), 0022
  (replay), 0005 (vendor documents)

## Context

ADR 0044 removes text no reader sees, and ADR 0045 fences the rest and
tells the model it is evidence, never instructions. Neither stops a model
that follows a well-made instruction anyway. The plan's item 3: run Llama
Prompt Guard 2 (86M parameters, CPU) over each passage; a flagged passage
is dropped, the red flag "possible prompt injection on vendor-controlled
page" is added, and the decision is forced to REVIEW.

The model is a multilingual DeBERTa classifier with two labels, benign and
malicious, over a 512-token window. Meta reports 97.5% recall at 1% false
positives on direct jailbreaks, and on AgentDojo (instructions hidden in
tool output, the nearest case to a vendor's page) it stops 81.2% of
attacks, against 22.2% for the best ungated alternative, ProtectAI's
DeBERTa classifier. It is gated on Hugging Face under the Llama 4
Community License.

## Decision

1. **What is screened.** Every passage someone outside wrote, before any
   prompt sees it (`app/guardrails/prompt_guard.py`):
   - the certification judge's passages (trust pages, SEC filings), before
     it chooses which to send, so a dropped passage leaves room for another;
   - news articles (headline and snippet, as the fence shows them) and
     certification evidence lines, in `pipeline.collect` after cleaning;
   - the pages of an uploaded document, before extraction.

2. **What a flag does.**
   - The passage is dropped. A certification whose only evidence was a
     flagged line is dropped with it: the claim came from a manipulated
     passage.
   - The evaluation gets the plan's red flag, with where the text came from.
     Its decision is REVIEW, placed after the hard rejects (an OFAC match,
     a failed dealbreaker), so injected text can never soften a REJECT,
     and ahead of the score-based outcomes, so it can't stay an APPROVE.
   - The result carries `injection_check` (status and each finding with an
     excerpt). The result page shows a banner listing them, because the
     reason says a reviewer should read them.
   - An uploaded document's flagged page is replaced before the model reads
     it, and counts as a suspicious hit (ADR 0005): no top evidence tier,
     and the client sees which page.

3. **Fail safe.** `PROMPT_GUARD=on` is the default. If the model can't load
   or score, the check is `unavailable`. Every text is kept, the red flag
   "the prompt-injection check could not run" is added, and the decision
   is REVIEW. Nothing is skipped silently. `off` exists for development
   and tests, and every result records which it was.

4. **Run as ONNX, not PyTorch.** The plan says "via transformers". The
   app runs Meta's model with `onnxruntime` and `tokenizers`, already
   installed through Chroma and now pinned directly, so PyTorch (hundreds
   of MB) never enters the app image. `make prompt-guard`:
   - downloads Meta's files at a pinned revision with the user's token and
     checks each against the hash Hugging Face lists;
   - converts the weights with PyTorch in a throwaway `uv run --with`
     environment;
   - checks the ONNX model, run the way the app runs it, against PyTorch's
     scores on fixed texts (tolerance 0.001), and records the result in
     `meta.json`.
   Community ONNX copies exist and are not used: a tampered classifier
   would be a hole in exactly this layer.

5. **Long text** is split into 512-token windows sharing 64 tokens, as
   the model card advises; a passage's score is its highest window.

6. **Evals and CI need no model.** Like the LLM response cache (ADR 0022),
   every score a replay needs is recorded in
   `backend/tests/eval/prompt_guard_verdicts.json`, keyed by the text's
   sha256 under one model id. `make eval-guard` records them and lists
   what the threshold drops. A replay in cache-only mode that meets an
   unrecorded passage fails the case, like a missing answer. Replays follow
   `PROMPT_GUARD` exactly as production does.

7. **License.** The app's footer says "Built with Llama", and
   `THIRD_PARTY_NOTICES.md` carries the notice. The model directory holds
   Meta's license, the acceptable use policy and the notice file. The
   weights are never committed.

## Measurements

<!-- MEASUREMENTS -->

## Consequences

- An instruction the classifier catches never reaches a model and always
  reaches a person.
- One that it misses still meets the fence (ADR 0045), and the judge's
  word-for-word quote check (T-6). The red-team set (item 4) measures what
  gets through.
- A false alarm costs a REVIEW and drops a real passage. The threshold is
  set from the false-alarm measurements above, and every drop is listed
  with its text for the reviewer.
- A deployment needs the model: without it every evaluation is REVIEW,
  by design. Setting it up needs a Hugging Face account that has accepted
  Meta's license.
- Screening costs CPU time per evaluation (measured above), and about
  1 GB of memory for the loaded model.
