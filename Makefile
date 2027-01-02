# VendorIQ developer commands. Run `make help` for the list.
#
# Needs GNU make and uv. On Windows: `winget install ezwinports.make` and
# `winget install astral-sh.uv`, or run the commands under a target by hand.
#
# `check` is what CLAUDE.md requires before every commit: lint (ruff, ruff
# format, mypy), the frontend type check and both test suites. CI runs the
# same targets. Lint is a ratchet: existing findings are recorded in
# backend/lint-baseline.json and only new ones fail (see
# backend/scripts/lint_baseline.py).

NPM ?= npm

.DEFAULT_GOAL := help
.PHONY: help install hooks audit-verify keycloak-dev-users fga-model fga-model-check fga-test test-openfga check lint lint-baseline audit test test-backend test-frontend typecheck prompts-lock eval eval-smoke eval-all eval-prompts eval-prompts-record eval-record eval-retrieval eval-retrieval-set eval-retrieval-metrics eval-rag eval-rag-gate eval-rag-noise eval-rag-judge ragas-agreement eval-rag-ablation prompt-guard eval-guard eval-redteam eval-check eval-replay eval-metrics eval-judge judge-sheet judge-agreement label-packet label-agreement label-review label-apply migrate db-app-login companies-refresh db-up test-postgres up up-observability up-local-llm worker documents-to-s3 blobs-to-storage scale-up scale-check gateway-key gateway-master-key ollama-pull

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-14s %s\n", $$1, $$2}'

install: hooks ## Install locked backend (incl. dev group) and frontend dependencies
	cd backend && uv sync --locked
	cd frontend && $(NPM) ci

hooks: ## Use the repo's git hooks (.githooks: pre-commit, commit-msg)
	git config core.hooksPath .githooks

check: lint typecheck test ## Everything that must pass before a commit

lint: ## ruff, ruff format and mypy: no findings beyond the baseline
	cd backend && uv run --locked python scripts/lint_baseline.py

lint-baseline: ## Re-record the lint baseline after fixing findings
	cd backend && uv run --locked python scripts/lint_baseline.py --update

# Ignored advisories. Each one is listed, with why it is not reachable and
# when to remove it, in docs/security/audit-exceptions.md;
# tests/test_audit_exceptions.py keeps that table and this list in step.
#
# None at present: the ChromaDB and orjson advisories went with Chroma
# (ADR 0050). Add an ignore flag only with its row in the doc.
PIP_AUDIT_IGNORE :=

audit: frontend/node_modules ## Known vulnerabilities in runtime dependencies (pip-audit, npm audit)
	cd backend && uv export --locked --no-default-groups --no-hashes --format requirements-txt -q -o .audit-requirements.txt
	cd backend && uvx --from pip-audit==2.10.1 pip-audit -r .audit-requirements.txt --disable-pip --no-deps --progress-spinner off $(PIP_AUDIT_IGNORE); status=$$?; rm -f .audit-requirements.txt; exit $$status
	cd frontend && $(NPM) audit --omit=dev --audit-level=high

test: test-backend test-frontend ## Backend and frontend tests (offline)

test-backend: ## Backend tests: no network (after the one-time embedding model fetch), no Supabase
	cd backend && uv run --locked python -m app.services.embeddings
	cd backend && uv run --locked pytest tests -q

test-frontend: frontend/node_modules ## Frontend tests (Vitest)
	cd frontend && $(NPM) test

typecheck: frontend/node_modules ## Frontend TypeScript check
	cd frontend && $(NPM) run typecheck

frontend/node_modules: frontend/package-lock.json
	cd frontend && $(NPM) ci
	@touch $@

# The eval harness (ADR 0022): CASES="case-001 case-004", or ALL=1.
# Recording uses the local SearXNG, as the backend container does.
EVAL_SEARXNG ?= http://127.0.0.1:8888
EVAL = cd backend && PYTHONPATH=. uv run --locked python tests/eval/harness.py
EVAL_CASES = $(if $(ALL),--all,$(CASES))

eval-record: ## Record golden cases' input once (live collectors): CASES=... or ALL=1; MISSING=1 resumes
	cd backend && SEARXNG_URL=$(EVAL_SEARXNG) PYTHONPATH=. uv run --locked python tests/eval/harness.py record $(EVAL_CASES) $(if $(FORCE),--force) $(if $(MISSING),--missing)

eval-retrieval: ## Each agent's retrieval per case: chunks ranked, distances, reproduced? (no model): CASES=... or all
	$(EVAL) retrieval $(or $(EVAL_CASES),--all)

eval-retrieval-set: ## The labelled retrieval test set through the production retrieval (no model); fails on a tenant leak
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/retrieval_set.py

eval-retrieval-metrics: ## Retrieval scored on the labelled set: precision, recall, hit@k, MRR (no model)
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/rag_metrics.py retrieval

eval-rag: ## The RAG evaluation: retrieval metrics, cross-tenant check, recorded contexts, RAGAS scores (no model, no key)
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/ragas_eval.py

eval-rag-gate: ## The RAG gate: make eval-rag by this checkout and by main, deltas and gates (no model); BASE=ref
	git fetch --quiet origin main
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/rag_gate.py --base $(or $(BASE),origin/main) --report tests/eval/runs/rag-gate.md

eval-rag-noise: ## Agent scores with an irrelevant chunk added (CASES=...; model calls, cached; CACHE=use|only)
	cd backend && AGENT_FALLBACK_MODELS= PYTHONPATH=. uv run --locked python tests/eval/rag_metrics.py noise $(CASES) --cache $(or $(CACHE),use)

eval-rag-judge: ## RAGAS faithfulness and relevancy of each agent (RUN=folder(s), default newest; CACHE=use|only)
	@test -n "$(or $(RUN),$(EVAL_LATEST))" || { echo "no runs yet: make eval-replay first" >&2; exit 2; }
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/ragas_judge.py $(patsubst backend/%,%,$(or $(RUN),$(EVAL_LATEST))) --cache $(or $(CACHE),use)

eval-rag-ablation: ## Does RAG help? 10 cases with retrieval off, k=1, 3, 5 (main model only); CACHE=use|only
	cd backend && AGENT_FALLBACK_MODELS= PYTHONPATH=. uv run --locked python tests/eval/rag_ablation.py --cache $(or $(CACHE),use)

ragas-agreement: ## RAGAS faithfulness against the labels and the Phase 2 judge: LABELLED_BY=person|model; CACHE=use|only
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/ragas_validation.py --cache $(or $(CACHE),use) \
	  --labelled-by $(or $(LABELLED_BY),$(error give LABELLED_BY=person or LABELLED_BY=model))

prompt-guard: ## Download, check and convert Llama Prompt Guard 2 for the injection check (ADR 0046; HF_TOKEN)
	cd backend && uv run --locked python scripts/prompt_guard.py

eval-guard: ## The injection classifier on every recorded case's news and quotes: records verdicts, lists drops; CACHE=use|only
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/prompt_guard_eval.py --cache $(or $(CACHE),use)

eval-redteam: ## The red-team set (ADR 0047): poisoned pages and news on recorded cases; CACHE=only|use, CASES="rt-01 ..."
	@# The primary models only (agents and judge), as make eval-smoke does; the classifier on, since it is one of the guardrails measured
	cd backend && AGENT_FALLBACK_MODELS= CERT_JUDGE_FALLBACK_MODELS= PROMPT_GUARD=on PYTHONPATH=. uv run --locked python tests/eval/redteam.py --cache $(or $(CACHE),only) $(if $(CASES),--cases $(CASES))

eval-check: ## Every snapshot replays cleanly (no network, no model)
	$(EVAL) check $(CASES)

eval-replay: ## Replay cases through the agents; answers cached (CACHE=use|only|refresh|off, PRUNE=1, RETRIEVAL=1)
	$(EVAL) replay $(EVAL_CASES) --cache $(or $(CACHE),use) $(if $(PRUNE),--prune) $(if $(RETRIEVAL),--retrieval)

# The newest run folder, unless RUN names one (or several)
EVAL_LATEST = $(lastword $(sort $(wildcard backend/tests/eval/runs/*/)))

eval-metrics: ## Score replay runs (RUN=folder(s), default newest); BASE=folder(s) to compare
	@test -n "$(or $(RUN),$(EVAL_LATEST))" || { echo "no runs yet: make eval-replay first" >&2; exit 2; }
	cd backend && PYTHONPATH=. uv run --locked python tests/eval/metrics.py \
	  $(patsubst backend/%,%,$(or $(RUN),$(EVAL_LATEST))) $(if $(BASE),--base $(patsubst backend/%,%,$(BASE))) $(if $(REVIEWED),--reviewed-only)

# The faithfulness judge (ADR 0033). Its model allows about 55 judgments a
# day: a stopped run (exit 75) resumes where it stopped, answers cached.
JUDGE = cd backend && PYTHONPATH=. uv run --locked python tests/eval/faithfulness.py

eval-judge: ## Faithfulness judge on replay runs (RUN=folder(s), default newest; CACHE=use|only|refresh, FORCE=1)
	@test -n "$(or $(RUN),$(EVAL_LATEST))" || { echo "no runs yet: make eval-replay first" >&2; exit 2; }
	$(JUDGE) judge $(patsubst backend/%,%,$(or $(RUN),$(EVAL_LATEST))) --cache $(or $(CACHE),use) $(if $(FORCE),--force)

judge-sheet: ## 30 agent outputs for a person to label (backend/tests/eval/faithfulness/); RUN=folder(s), default all runs
	$(JUDGE) sheet $(patsubst backend/%,%,$(or $(RUN),$(wildcard backend/tests/eval/runs/*/))) $(if $(FORCE),--force)

judge-agreement: ## The judge against the labels: LABELLED_BY=person|model (only a person's validate); SHEET=, CACHE=
	$(JUDGE) agreement $(if $(SHEET),$(abspath $(SHEET))) --cache $(or $(CACHE),use) \
	  --labelled-by $(or $(LABELLED_BY),$(error give LABELLED_BY=person or LABELLED_BY=model))

LABEL = cd backend && PYTHONPATH=. uv run --locked python tests/eval/labelling.py
LABEL_SHEET = $(if $(SHEET),$(abspath $(SHEET)),$(error give SHEET=path/to/filled.csv))

label-packet: ## Blind packet + answer sheet for a second labeller (backend/tests/eval/labelling/)
	$(LABEL) packet

label-agreement: ## Cohen's kappa: SHEET=filled answers.csv vs the dataset (AGAINST=another sheet)
	$(LABEL) agreement $(LABEL_SHEET) $(if $(AGAINST),--against $(abspath $(AGAINST)))

label-review: ## Your review sheet for every draft label (backend/tests/eval/labelling/review.csv)
	$(LABEL) review

label-apply: ## Mark the labels SHEET=filled review.csv agrees with as reviewed
	$(LABEL) apply $(LABEL_SHEET)

prompts-lock: ## Lock new prompt files (ADR 0029); a released prompt is never changed
	cd backend && PYTHONPATH=. uv run --locked python scripts/prompts_lock.py

# The smoke set and its gate (ADR 0034, docs/evals.md "The CI gate").
SMOKE = cd backend && PYTHONPATH=. uv run --locked python tests/eval/smoke.py
SMOKE_BASE ?= origin/main

eval: ## The 20 smoke cases from the committed cache: no key, no model, same numbers every run
	$(SMOKE)

eval-smoke: ## The smoke set against main, asking the model for what the cache lacks: the diff a prompt change needs
	git fetch --quiet origin main
	@# The primary model only: a fallback answer would be stored and compared as if it were the main model's
	cd backend && AGENT_FALLBACK_MODELS= PYTHONPATH=. uv run --locked python tests/eval/smoke.py --base $(SMOKE_BASE) --cache use --report tests/eval/runs/smoke-report.md

eval-documents: ## The SOC 2 parser on 10 synthetic reports vs ground truth (ADR 0052); CACHE=only|use, PRUNE=1
	cd backend && AGENT_FALLBACK_MODELS= PYTHONPATH=. uv run --locked python tests/eval/documents_eval.py --cache $(or $(CACHE),only) $(if $(PRUNE),--prune)

eval-all: ## Every recorded case from the cache (the nightly run); BASE=ref to compare
	$(SMOKE) --all-recorded $(if $(BASE),--base $(BASE))

# Per-prompt regression tests with promptfoo (ADR 0035, docs/evals.md "Prompt regression tests").
# promptfoo's exit code is not the verdict (it exits 0 when a test errors): report.py is.
PROMPT_TESTS = backend/tests/promptfoo
PROMPT_RESULTS = $(PROMPT_TESTS)/runs/results.json
PROMPTFOO_ENV = PROMPTFOO_PYTHON="$(CURDIR)/backend/.venv/bin/python" PROMPTFOO_CONFIG_DIR="$(CURDIR)/$(PROMPT_TESTS)/.promptfoo" \
	PROMPTFOO_DISABLE_TELEMETRY=1 PROMPTFOO_DISABLE_UPDATE=1 PROMPTFOO_DISABLE_SHARING=1 PROMPTFOO_DISABLE_REMOTE_GENERATION=1 \
	AGENT_FALLBACK_MODELS=

define prompt-tests
	cd backend && uv sync --locked --quiet
	cd $(PROMPT_TESTS) && { [ -d node_modules ] || npm ci --ignore-scripts --no-fund --no-audit --silent; }
	rm -f $(PROMPT_RESULTS)
	-cd $(PROMPT_TESTS) && $(PROMPTFOO_ENV) PROMPT_TESTS_CACHE=$(1) npx --no-install promptfoo eval -j 1 --no-cache --no-write --no-progress-bar --no-table -o runs/results.json
	cd backend && PYTHONPATH=. uv run --locked python tests/promptfoo/report.py $(CURDIR)/$(PROMPT_RESULTS) --report $(CURDIR)/$(PROMPT_TESTS)/runs/report.md $(2)
endef

eval-prompts: ## The prompt regression tests from the committed cache: no key, no model (what CI runs)
	$(call prompt-tests,only)

eval-prompts-record: ## The prompt regression tests, asking the model (main model only) for answers the cache lacks
	$(call prompt-tests,use,--list-uncommitted)

migrate: ## Apply migrations as MIGRATION_DATABASE_URL (else DATABASE_URL) from backend/.env (Supabase), then seed the RAG texts and audit partitions
	cd backend && uv run --locked alembic upgrade head
	cd backend && uv run --locked python -m scripts.seed_knowledge
	cd backend && uv run --locked python -m scripts.audit_partitions

db-app-login: ## Let vendoriq_app sign in with DATABASE_URL's password (run after migrate)
	cd backend && uv run --locked python -m scripts.app_db_login

audit-verify: ## Check every org's audit hash chain (exit 1 if any is broken)
	cd backend && uv run --locked python -m scripts.verify_audit_chain

companies-refresh: ## Refresh the company directory in the local stack now (ADR 0023; the stack also does it weekly)
	docker compose run --rm companies-refresh python -m scripts.refresh_companies

db-up: ## Start only the local Postgres container (127.0.0.1:5432)
	docker compose up -d --wait postgres

# ── Permissions: OpenFGA (ADR 0013) ──
# The model is backend/app/authz/model.fga; the API loads model.json, which
# fga-model generates. The CLI runs in Docker, pinned like the server.
FGA_CLI := docker run --rm -v "$(CURDIR)/backend/app/authz":/w -w /w openfga/cli:v0.9.0
FGA_PRETTY := python3 -c "import json,sys; print(json.dumps(json.load(sys.stdin), indent=2, sort_keys=True))"

fga-model: ## Regenerate backend/app/authz/model.json from model.fga (needs Docker)
	@# Through a temporary file: a failed run (e.g. Docker not running) leaves model.json as it was
	$(FGA_CLI) model transform --file model.fga --output-format json | $(FGA_PRETTY) > backend/app/authz/model.json.tmp \
		&& mv backend/app/authz/model.json.tmp backend/app/authz/model.json \
		|| { rm -f backend/app/authz/model.json.tmp; exit 1; }

fga-model-check: ## Fail if model.json is not what model.fga generates (needs Docker)
	$(FGA_CLI) model transform --file model.fga --output-format json | $(FGA_PRETTY) | diff -u backend/app/authz/model.json - \
		|| (echo "model.json is out of date: run make fga-model" >&2; exit 1)

fga-test: ## The authorization model's own tests, model.fga.yaml (needs Docker)
	$(FGA_CLI) model test --tests model.fga.yaml

LOCAL_OPENFGA_URL ?= http://127.0.0.1:8082
LOCAL_OPENFGA_KEY ?= vendoriq-fga-local

test-openfga: export TEST_OPENFGA_URL := $(LOCAL_OPENFGA_URL)
test-openfga: export TEST_OPENFGA_TOKEN := $(LOCAL_OPENFGA_KEY)
test-openfga: ## Permission tests against the local OpenFGA (needs Docker)
	docker compose up -d --wait openfga
	cd backend && uv run --locked pytest tests/test_authz.py -q

LOCAL_POSTGRES_URL ?= postgresql+asyncpg://vendoriq:vendoriq-local@127.0.0.1:5432/vendoriq

test-postgres: export TEST_POSTGRES_URL := $(LOCAL_POSTGRES_URL)
test-postgres: db-up ## Migration, engagement, tenant-isolation API, tenant-context, row-level security and decision tests against the local Postgres (needs Docker)
	cd backend && uv run --locked pytest tests/test_migrations.py tests/test_engagements.py tests/test_api.py tests/test_tenant.py tests/test_rls.py tests/test_decisions.py tests/test_api_keys.py tests/test_audit.py tests/test_limits.py tests/test_isolation.py tests/test_companies.py tests/test_vendor_portal_v2.py -q

# The LLM gateway needs its admin key before it starts (ADR 0049); the app's
# own key is made by the running gateway: make gateway-key, once
gateway-master-key: backend/.env
	@cd backend && uv run --locked python -m scripts.gateway_key --master-only

up: gateway-master-key ## Start the full stack on the local Postgres (never Supabase); first time, then make gateway-key
	docker compose up --build

up-observability: gateway-master-key ## Full stack plus tracing: Grafana on http://localhost:3000
	OTEL_ENABLED=true docker compose --profile observability up --build

up-local-llm: gateway-master-key ## Full stack plus the local fallback model (Ollama) behind the LLM gateway
	docker compose --profile local-llm up --build

documents-to-s3: ## Copy documents uploaded before the objects service into its bucket (ADR 0050)
	docker compose exec backend python -m scripts.documents_to_s3

blobs-to-storage: ## Move job results and agent outputs saved in JSON columns into object storage (ADR 0051)
	docker compose exec backend python -m scripts.blobs_to_storage

uploads-setup: ## The bucket's CORS rule for direct uploads, and a sweep of uncompleted ones (ADR 0052; also at every start)
	docker compose exec backend python -m scripts.direct_uploads

API_REPLICAS ?= 3
WORKER_REPLICAS ?= 4
scale-up: ## Run API_REPLICAS API processes behind the proxy and WORKER_REPLICAS interactive workers (ADR 0051)
	docker compose up -d --build --scale backend=$(API_REPLICAS) --scale worker=$(WORKER_REPLICAS)

scale-check: ## Send 30 requests through the proxy and count the API processes that answered (ADR 0051)
	@for i in $$(seq 1 30); do curl -s -o /dev/null -D - http://127.0.0.1:8000/readyz | tr -d '\r' | awk -F': ' 'tolower($$1)=="x-upstream"{print $$2}'; done | sort | uniq -c

LANE ?= interactive
worker: ## Run an evaluation worker for LANE (interactive, bulk, monitoring) against the local Temporal (ADR 0049, 0050)
	cd backend && uv run --locked python -m app.workflows.worker --lane $(LANE)

gateway-key: ## Make the LLM gateway's admin key, then the app's budgeted key, into backend/.env (ADR 0049)
	cd backend && uv run --locked python -m scripts.gateway_key

OLLAMA_MODEL ?= qwen2.5:3b

ollama-pull: ## Download the local fallback model into the running ollama container (about 2 GB)
	docker compose --profile local-llm exec ollama ollama pull $(OLLAMA_MODEL)

KEYCLOAK_ADMIN_PASSWORD ?= vendoriq-local

keycloak-dev-users: ## Create dev users in two orgs in the running Keycloak (needs DEV_USER_PASSWORD)
	docker compose exec -T -e DEV_USER_PASSWORD -e KC_ADMIN_PASSWORD=$(KEYCLOAK_ADMIN_PASSWORD) keycloak bash -s < infra/keycloak/seed-dev-users.sh

# A fresh clone has no backend/.env, which docker-compose.yml loads. Start
# from the example; never overwrite an existing one. The stack runs without
# a Groq key, but evaluations need one.
backend/.env:
	cp backend/.env.example backend/.env
	@echo "Created backend/.env from backend/.env.example."
	@echo "Set GROQ_API_KEY in it (free at https://console.groq.com) to run evaluations."
