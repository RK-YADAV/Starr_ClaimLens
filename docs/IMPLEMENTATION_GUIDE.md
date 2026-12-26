# Implementation Guide: Starr Health Claims Copilot

**Audience:** An autonomous coding agent (or engineer) building the system
**Read first:** `docs/Problem_Statement.md` (requirements), `docs/ARCHITECTURE.md` (design)
**Deadline:** Submission by Sunday 27 Dec 2026, 11:59 PM IST
**Hard date:** Change request released 23 Dec 2026, 10:00 AM. Do not implement the new claim type or co-pay rule before release.

> **Architecture update:** This older implementation guide is superseded wherever it conflicts with [PROPOSAL_ARCHITECTURE.md](./PROPOSAL_ARCHITECTURE.md). Claim flows use PyMuPDF first and only the approved `gpt-4.1-mini` / `text-embedding-3-small` Foundry deployments. Do not use Ollama, external web search, or a separate Form Recognizer/Document Intelligence resource.

---

## 0. Ground rules (apply throughout)

1. **Never compute money with a model.** Amounts come only from `rules/engine.py`, using `decimal.Decimal`. Never use `float` for money.
2. **Never commit secrets.** SOAP credentials, model keys, and database passwords are read from environment variables. Provide `.env.example` with local endpoints and obvious sample-only placeholders; leave real secrets empty. Add `.env` to `.gitignore`.
3. **Never let runtime code import gold data.** Files under `eval/gold/` may be read only by `eval/run_eval.py`.
4. **Never log document content or credentials.** Log IDs, stage names, codes, durations, and scores only.
5. **Keep every stage idempotent.** Key work by `(claim_id, file_sha256, stage, stage_version)`. Re-running must not duplicate rows.
6. **Every value carries provenance.** Use one of `extracted`, `inferred`, `calculated`, `human`.
7. **Stop and report if a requirement is ambiguous** rather than inventing behaviour, except where this guide gives a default.

### 0.1 Local-first implementation and connection placeholders

The default development, test, and demonstration profile runs locally with Docker Compose. It must not require a cloud account, hosted model key, public object store, or connection to the insurer's sandbox.

| Requirement | Local default | Connection placeholder / production boundary |
|---|---|---|
| Relational database and durable queue | Compose-managed PostgreSQL on the private Compose network | `DATABASE_URL` is configurable; do not substitute a public database endpoint |
| Original files and page images | Compose-managed MinIO on the private Compose network, or a local filesystem adapter for unit tests | `OBJECT_STORE_ENDPOINT` and bucket are configurable; deployment owner supplies an India-resident endpoint |
| OCR and image processing | PyMuPDF for clean digital PDFs; only flagged pages use the approved vision extractor when Foundry is configured | Never send clean digital pages to a model; unreadable pages remain unresolved if no approved extractor is available |
| LLM assistance | `gpt-4.1-mini` only for flagged-page visual extraction and post-adjudication English/Hindi notices/explanations | `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY` are environment/secret-manager values; no adjudication or arithmetic is delegated |
| Policy retrieval | Local section/page-preserving TF-IDF retrieval, optionally hybridized with `text-embedding-3-small` | Keep exact citation metadata bound to each vector; do not embed or send whole PDFs |
| SOAP core | Local mock SOAP server implementing the required WSDL/operations and deterministic fixtures | `SOAP_WSDL_URL` and `SOAP_ENDPOINT` are placeholders. The real insurer URL and credentials are supplied by the deployment owner and must be explicitly opted into |
| Evaluation pack serving | Local static HTTP server bound to loopback or the Compose network | Use only the local pack URL; do not require a third-party file host |

Use clearly named sample-only credentials in local Compose configuration (for example, `local-dev-only`); never reuse sandbox credentials or commit real secrets. `.env.example` documents variable names and safe local placeholders, while `.env` remains ignored. The application must start with the local profile and no external API keys. If the optional local model is unavailable, rule-based classification/extraction may proceed where supported; unresolved evidence becomes a review/query, never a fabricated value.

For URL-based intake, accept only URLs on an explicit configured allowlist. In the local profile, allow only the configured local evaluation file server; reject arbitrary public, private-network, link-local, and metadata-service destinations, even when they resolve to a private address. Validate DNS results and every redirect target, and pin the validated destination for the request to reduce DNS-rebinding risk. Enforce file count, byte-size, content-type, and timeout limits while downloading. This keeps the required URL-based eval contract usable without turning the intake route into an unrestricted network fetcher.

Do not silently treat the local mock as a successful production core connection. Label/mock-mode responses as simulated, keep core submission disabled unless a local mock or explicitly configured real adapter is selected, and expose the selected mode in health/operations diagnostics without exposing credentials.

Suggested `.env.example` values (the local passwords are deliberately non-secret development placeholders and must never be reused):

```dotenv
APP_ENV=local
DATA_REGION=IN
DATABASE_URL=postgresql+psycopg://copilot:local-dev-only@postgres:5432/claims
OBJECT_STORE_MODE=minio
OBJECT_STORE_ENDPOINT=http://minio:9000
OBJECT_STORE_BUCKET=claims-local
OBJECT_STORE_ACCESS_KEY=local-dev-only
OBJECT_STORE_SECRET_KEY=local-dev-only
SOAP_MODE=mock
SOAP_WSDL_URL=http://soap-mock:8080/?wsdl
SOAP_ENDPOINT=http://soap-mock:8080/soap
SOAP_USERNAME=
SOAP_PASSWORD=
AZURE_OPENAI_ENDPOINT=
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4.1-mini
AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small
EVAL_HOOK_ENABLED=false
EVAL_FILE_BASE_URL=http://host.docker.internal:8765
PUBLIC_API_BASE_URL=http://127.0.0.1:8000
```

For native (non-Compose) execution, use loopback hostnames/ports instead of Compose service names. The local mock account and local database/object-store credentials are for isolated development only. Replace every `local-dev-only` value with a generated local secret before sharing the stack on a network. Keep `.env.example` aligned with validated settings and document which values are required for each mode. `PUBLIC_API_BASE_URL` is used to form an absolute `status_url` reachable by the caller; never derive it from an untrusted `Host` header.

### 0.2 Discovery and five-officer pilot deliverables

Before coding the workflow, record the assumptions, user roles, current baseline, system boundaries, and unresolved questions in the README or proposal; do not create an untracked planning artifact. Configure a **five-officer pilot** using synthetic or explicitly approved India-resident claims. Start in shadow/recommendation mode, compare recommendations with officer outcomes, and do not enable automatic payment or bypass the SOAP approval boundary.

Capture baseline and pilot values for median/P90 intake-to-recommendation and intake-to-final-decision time, field-level extraction F1, decision accuracy, payable amount error (including percent within 2%), officer acceptance/override/query rates, false-positive fraud-flag rate, queue retry/failure rate, SOAP submission/reconciliation success, per-claim local compute/model cost, and per-stage latency. For each metric, document the measurement source, sample window, and a proposed expand/revise/stop threshold. Use the 20 gold claims for repeatable offline evaluation and pilot observations for workflow metrics; do not represent synthetic test results as live production outcomes.

Record mitigations for wrong extraction, policy ambiguity, false fraud signals, duplicate core submissions, unavailable local services, credential leakage, and data leaving India. Expansion requires reviewer sign-off on accuracy, privacy, officer workload, and core reconciliation; unresolved high-impact errors keep the pilot in shadow mode.

---

## 1. Repository layout

Use this as the required repository structure. Replace the illustrative policy directory names with stable IDs for the three supplied wordings, and add narrowly scoped modules/tests as needed without moving the defined boundaries:

```
claims-copilot/
├── README.md
├── .env.example
├── .gitignore
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml
├── CHANGELOG.md
├── config/
│   ├── quality.yaml            # quality thresholds (section 5.2)
│   ├── queue.yaml              # retry and backoff settings
│   └── features.yaml           # feature flags, including eval hook
├── policies/
│   ├── policy_A/
│   │   ├── v1/rules.yaml
│   │   └── v1/clauses.json     # clause index with page references
│   ├── policy_B/...
│   └── policy_C/...
├── src/copilot/
│   ├── __init__.py
│   ├── api/                    # FastAPI routes
│   │   ├── intake.py
│   │   ├── claims.py
│   │   ├── workbench.py
│   │   ├── eval_hook.py        # only mounted when EVAL_HOOK_ENABLED=true
│   │   ├── auth.py             # local session login and role checks
│   │   └── main.py             # app factory, health checks, router mounting
│   ├── queue/
│   │   ├── models.py           # job table
│   │   ├── worker.py
│   │   └── backoff.py
│   ├── pipeline/
│   │   ├── render.py           # page images, rotation, quality score
│   │   ├── ocr.py
│   │   ├── classify.py
│   │   ├── extract.py
│   │   └── consistency.py      # cross-document gate
│   ├── policy/
│   │   ├── loader.py
│   │   └── clause_search.py    # LLM-assisted clause location only
│   ├── rules/
│   │   ├── engine.py           # deterministic adjudication
│   │   └── models.py           # line, step, decision dataclasses
│   ├── fraud/
│   │   ├── checks.py
│   │   └── tamper.py
│   ├── soap/
│   │   ├── client.py           # zeep wrapper
│   │   ├── session.py          # session creation and re-auth
│   │   └── reconcile.py
│   ├── mock_core/              # local SOAP WSDL, fixtures, and mock server
│   ├── audit/
│   │   └── log.py              # append-only writer
│   ├── storage/
│   │   └── objects.py          # local filesystem / local MinIO adapter
│   ├── llm/
│   │   └── provider.py         # optional local model interface; no hosted default
│   └── db/
│       ├── models.py           # SQLAlchemy models
│       └── migrations/         # Alembic
├── web/                        # workbench templates and static files
├── tests/
│   ├── unit/
│   ├── contract/               # local SOAP mock tests; real-core tests opt-in only
│   └── e2e/
├── scripts/
│   └── serve_eval_files.py     # local-only pack file server
└── eval/
    ├── run_eval.py
    ├── gold/                   # 20-claim gold set (eval only)
    └── reports/
```

---

## 2. Build order and phases

Complete each phase to its acceptance criteria before starting the next. Commit at the end of each numbered step, with a message naming the step.

| Phase | Days (from 21 Dec) | Output |
|---|---|---|
| A. Foundations | Day 1 | Skeleton, database, queue, config |
| B. Pipeline | Days 1 to 3 | Render, OCR, classify, extract, quality scoring |
| C. Adjudication | Days 3 to 4 | Policy loader, rules engine, citations |
| D. Fraud and consistency | Day 4 | Checks and flags |
| E. Eval harness | Day 4 | Reproducible scoring against gold set |
| F. Workbench | Days 5 to 6 | Queue, claim view, officer actions, audit |
| G. SOAP adapter | Day 6 | Session, submission, idempotency, reconciliation |
| H. Change request | Day 7 morning (after 23 Dec release) | New claim type, co-pay rule, changelog, tests |
| I. Hardening and submission | Day 7 | Docker Compose, README, final eval run, push |

---

## 3. Phase A: Foundations

**A1. Project scaffold.** Create the layout in section 1. Use Python 3.12. Dependencies in `pyproject.toml`: `fastapi`, `uvicorn`, `sqlalchemy`, `alembic`, `psycopg[binary]`, `pydantic`, `pydantic-settings`, `pyyaml`, `zeep`, `pymupdf`, `httpx`, `pytest`, and `jinja2` as required by selected components. PyMuPDF is a runtime dependency; no Tesseract/OCR service is required.

Use pinned, compatible versions and a lock file. Add `python-multipart` for upload routes, `argon2-cffi` for password hashing, and the project's chosen migration/test dependencies where needed. Store credentials only in environment variables or the deployment secret manager.

Acceptance: `pytest` runs and `uvicorn copilot.api.main:app` starts in local mode without cloud credentials or external service access. The import path must match the configured `src/` layout (for example, install the package in editable mode and run `uvicorn copilot.api.main:app`).

**A2. Configuration.** Read deployment credentials only from `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY`, with `AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4.1-mini` and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small`; leave endpoint/key empty in `.env.example`. Also load `DATABASE_URL`, `OBJECT_STORE_ENDPOINT`, `OBJECT_STORE_BUCKET`, `OBJECT_STORE_ACCESS_KEY`, `OBJECT_STORE_SECRET_KEY`, `OBJECT_STORE_MODE`, `SOAP_MODE`, `SOAP_WSDL_URL`, `SOAP_ENDPOINT`, `SOAP_USERNAME`, `SOAP_PASSWORD`, `EVAL_HOOK_ENABLED` (default `false`), `EVAL_FILE_BASE_URL`, `DATA_REGION` (must equal `IN` for the process to start), and `APP_ENV`. Provide a local `.env.example` using placeholders or Compose service names, never real credentials. `SOAP_MODE=mock`, local database/object-store endpoints, `DATA_REGION=IN`, and `EVAL_HOOK_ENABLED=false` are the safe defaults. Model calls are opt-in; the app must start without Foundry credentials, and missing extraction evidence remains a review/query rather than a fabricated value.

The process refuses to start if `DATA_REGION` is not `IN`, if the selected mode lacks its required configuration, or if a non-local LLM endpoint is configured in local mode. Do not require a hosted model key in order to start.

Acceptance: starting the app with `DATA_REGION=US` exits with a non-zero code and a clear message. Starting local mode with no real credentials succeeds; an invalid external-mode configuration fails clearly before accepting claim data.

**A3. Database.** Define the tables in `docs/ARCHITECTURE.md` section 4: `claim`, `file`, `page`, `job`, `field`, `bill_line`, `policy_version`, `calculation_step`, `flag`, `decision`, `audit_event`, `submission`. Add `file_version` and `supersedes_page_id` to support resubmission, plus the minimum `user`, `claim_assignment`, and `officer_task` records needed for authenticated workbench assignment and core mismatch/resubmission follow-up. Store only a one-way password hash and a hash of any persisted session token. Include timestamps, foreign keys, status constraints, indexes for queue/status/hash lookups, and transaction boundaries needed for job claiming and audit writes. Create the first Alembic migration.

Acceptance: `alembic upgrade head` on an empty database creates all tables with primary keys and the unique constraints `file(claim_id, sha256)` and `submission(idempotency_key)`.

**A4. Job queue.** Implement `queue/worker.py` using `SELECT ... FOR UPDATE SKIP LOCKED` on the `job` table. Each job has `status` (`queued`, `running`, `succeeded`, `failed`), `attempts`, `next_run_at`, `last_error_code`, and `idempotency_key`. Read `config/queue.yaml`: `max_attempts: 3`, `base_delay_seconds: 2`, `max_delay_seconds: 120`, `jitter: full`.

Backoff formula: `delay = min(max_delay, base * 2^(attempt-1))`, then `random.uniform(0, delay)` for full jitter.

Acceptance tests in `tests/unit/test_queue.py`:
- Two workers never claim the same job.
- A job that raises a transient error is retried with increasing `next_run_at`.
- After the third failed attempt the job is `failed` with its error code.
- Re-enqueueing an existing idempotency key creates no new row.

**A5. Audit writer.** `audit/log.py` exposes `record(actor, action, entity_type, entity_id, before, after, reason)`. It only inserts. It exposes no update or delete function. A test asserts that the module has no function named `update` or `delete`.

---

## 4. Phase B: Pipeline

**B1. Intake endpoint.** `POST /api/claims` (authenticated internal intake) and `POST /api/eval/claims` (eval hook, section 8).

Request validation: `claim_id` (1 to 64 characters, `[A-Za-z0-9_-]`), `policy_number` (must resolve to an installed policy configuration), `files` (1 to 50 URLs or uploads, each up to 25 MB, types `application/pdf`, `image/jpeg`, `image/png`). Enforce the local URL allowlist from section 0.1; do not fetch arbitrary user-supplied URLs. Validate file signatures in addition to declared MIME type.

On accept: create or version the `claim` row with status `queued`, stream each file to temporary local storage while enforcing the byte limit, compute SHA-256, then persist under `claims/{claim_id}/{sha256}.{ext}` through the configured local object-store adapter. Insert `file` rows, create one `job` per file for stage `render`, and return `202` with `status_url`. Remove incomplete temporary files on validation or download failure. Intake must be transactional with respect to claim/file/job metadata.

Duplicate handling: if the same SHA-256 already exists within the same claim, skip it and record `duplicate_file_in_claim` on the claim. The file is not processed twice.

**B2. Render (`pipeline/render.py`).**
- PDFs: rasterise each page at 200 DPI with PyMuPDF. If a page contains an embedded text layer, also store that text and mark the page `has_text_layer`.
- Images: load with Pillow and apply EXIF orientation.
- Rotation: preserve the PDF page rotation and flag image-only/low-text pages for the configured visual extractor; do not introduce a separate OCR service.
- Deskew: estimate skew with a Hough transform on the binarised page. Rotate to correct residual skew.
- Quality score: implement the four measures and weights in `ARCHITECTURE.md` section 3.8 exactly. Read thresholds from `config/quality.yaml`.
- Store the quality score and band (`good`, `low_quality`, `unreadable`) on the `page` row.

Acceptance tests in `tests/unit/test_quality.py`: a synthetic sharp image scores at least 80; a Gaussian-blurred version scores below 60; a 15-degree skewed image scores below 40 on the skew component; a 90-degree rotated input is corrected before scoring.

**B3. Extraction (`copilot/ocr.py`).** Use PyMuPDF on clean digital pages, retaining exact page, line, and bounding-box provenance. Render only scanned, table-heavy, form-like, low-text, or low-quality pages to images and send them to the `gpt-4.1-mini` vision deployment through `Tier2Extractor`, in batches of at most five pages. Require strict structured JSON; if Foundry is unavailable, mark those pages for review without invoking another OCR model or fabricating text.

**B4. Classification (`pipeline/classify.py`).** Rule first: keyword sets per document type (for example "Total", "GST", "Bill No" for `bill`; "Discharge", "Diagnosis", "Date of Discharge" for `discharge`; "Rx", "Tab", "Dose" for `prescription`; "Aadhaar", "PAN", "Passport", "Date of Birth" for `id`). If the rules yield a single type with at least 3 keyword hits, accept. Otherwise call the LLM provider with the OCR text and require JSON output `{"type": "...", "handwritten": true|false, "confidence": 0 to 1}`. Labels allowed: `bill`, `discharge`, `prescription`, `id`, `other`. A page with `handwritten: true` gets the `handwritten` flag, and its fields are capped at `needs_review`.

Acceptance: a fixture set of 10 labelled pages from the claims pack achieves at least 85% classification accuracy. Record the result in `eval/reports`.

**B5. Extraction (`pipeline/extract.py`).** Use layout templates for each hospital format found in the pack, identified by the bill's header text. Fall back to regular expressions and then to the LLM for fields not found. The LLM must return JSON only, with `value` and `source_text` for each field, and the `source_text` must appear verbatim in the OCR output. If it does not, discard the value and mark the field `missing`.

Each value stored in `field` records: name, value, page ID, bounding box of the source words, confidence, status, and provenance. Bill line items are stored in `bill_line` with description, quantity, unit amount, amount, and linked-charge group (for room-related charges, the group key is `room`).

Field confidence and status follow the bands in `ARCHITECTURE.md` section 3.8.

Acceptance: on the 20 gold claims, field F1 for `patient_name`, `admission_date`, `discharge_date`, `diagnosis`, and `total_billed` is recorded in the eval report. Target: at least 0.90 F1 on these five fields. Record the actual value even if the target is missed.

**B6. Consistency gate (`pipeline/consistency.py`).** Compare `patient_name` (normalised: uppercase, collapse whitespace, remove titles Mr, Mrs, Ms, Dr), `admission_date`, and `discharge_date` across all documents in the claim. Compare the sum of `bill_line.amount` with `total_billed` on each bill; tolerance is 1.00 INR. Output: pass, or a list of conflicts with reason `CONFLICTING_FIELD`.

**B7. Stage completion.** When all file jobs finish, enqueue `adjudicate` for the claim. If any file job failed after retries, record the query reason `PIPELINE_STAGE_FAILED`. Do not mark the claim `failed` unless a required document type has no processed page at all.

Stage transitions must be derived from persisted job states, not in-memory counters. A worker restart must resume queued or retryable work. Use bounded worker concurrency so one large PDF bundle cannot exhaust local CPU or memory.

---

## 5. Phase C: Adjudication

**C1. Policy loader (`policy/loader.py`).** Load `policies/{policy}/{version}/rules.yaml`, validate it with Pydantic models, and compute a SHA-256 of the file. Store the policy version and hash on the claim at adjudication time. Policies are never edited in place. Changes create a new version directory.

**C2. Rule schema.** `rules.yaml` contains (illustrative schema; policy values and clause references must be derived from the supplied policy PDFs, never guessed):

```yaml
policy_number: "string"
version: "v1"
effective_from: "YYYY-MM-DD"
room_rent:
  limit_per_day: "decimal"
  proportional_deduction: true
  linked_charge_groups: ["room", "nursing", "doctor_visit"]
copay:
  percent: "decimal"
  applies_to: ["all"]
sub_limits:
  - name: "string"
    applies_to_categories: ["string"]
    amount_cap: "decimal"
waiting_periods:
  - name: "string"
    days: 0
    applies_to_diagnoses: ["string"]
exclusions:
  - category: "string"
    clause_ref: {"document": "string", "page": 0}
claim_types:
  - code: "string"
    requires_documents: ["bill", "discharge"]
```

Every rule that affects money has a `clause_ref` with document name and page. A rule without a clause reference fails validation.

Create one policy directory for each actual policy in the pack. Convert policy wording into versioned clause indexes with stable document/page/section identifiers. Where the source wording is ambiguous or a machine-readable monetary rule cannot be established, leave the rule unresolved and route the affected claim to `query`; do not fill placeholders with invented coverage limits, waiting periods, or co-pay values.

**C3. Clause search (`policy/clause_search.py`).** Used only when a term the claim needs has no encoded rule. Input: the question and the clause index. Output: JSON `{"clause_ref": {...}, "quote": "..."}`. Validate that `quote` appears verbatim in the clause index. If it does not, return `UNCITED_CLAUSE`. The output of this module is a citation, never an amount.

**C4. Rules engine (`rules/engine.py`).** Pure functions, no database or network access. Signature: `adjudicate(claim: ClaimFacts, policy: PolicyRules) -> Decision`.

Processing order, per bill line:

1. Excluded? If the line's category matches an exclusion, `allowed = 0`, step records the exclusion clause.
2. Room-rent proportional deduction: if the claim's daily room charge exceeds `room_rent.limit_per_day`, the ratio `limit / actual` applies to every line in each linked group. `allowed = amount * ratio`.
3. Sub-limit: cap the cumulative allowed amount per category at `amount_cap`.
4. Waiting period: if admission occurred before the waiting period ended for the diagnosis, `allowed = 0`.
5. Co-pay: `payable_line = allowed * (1 - copay.percent / 100)`.
6. Round each line to 2 decimal places with `ROUND_HALF_UP` after all steps.

Claim total: sum of `payable_line`. Decision mapping: total equals billed → `approve`; total is zero → `reject`; otherwise → `partial`. Any unresolved quality reason, consistency conflict, or uncited clause changes the decision to `query` with those reason codes. Preserve a computed payable amount as a provisional recommendation when the available facts and rules still support the calculation; use `null` only when there is insufficient evidence to calculate any defensible amount. A query is a completed recommendation for the eval API, not a pending worker job.

Every step appends a `calculation_step` with rule ID, inputs, output, and clause reference. The engine returns the full step list.

Acceptance tests in `tests/unit/test_engine.py`: at least one test per rule, plus a test that a claim with no reason codes produces identical output on repeated runs, and a test that no float is used (`Decimal` only).

**C5. Decision versioning.** Each adjudication run creates a `decision` row with a version number that increments. Earlier versions are kept.

---

## 6. Phase D: Fraud and quality flags

**D1. Checks (`fraud/checks.py`).** Implement four checks returning a list of flags. Each flag contains `check_id`, `compared_values`, `affected_pages`, and `severity` (`review`).

- `duplicate_bill`: same SHA-256 in another claim, or same hospital name, admission date, and `total_billed` in another claim. Compare against all claims in the database.
- `impossible_dates`: discharge before admission, or either date later than the current date.
- `total_mismatch`: sum of lines differs from stated total by more than 1.00 INR.
- `name_age_mismatch`: normalised names differ with similarity below 0.85 (`difflib.SequenceMatcher`), or ages differ by more than 1 year across documents.

**D2. Tamper checks (`fraud/tamper.py`).** Implement exactly the four checks in `ARCHITECTURE.md` section 3.8. Produce `tamper_or_quality` flags only.

**D3. Flag storage.** Write each flag to the `flag` table with status `open`. Officer actions in the workbench may set `dismissed` or `confirmed`, each with a reason and an audit event.

Acceptance: fixture tests with a planted duplicate, an impossible date, a total mismatch, and a name mismatch each produce exactly one flag of the correct type.

---

## 7. Phase E: Eval harness

**E1. Harness (`eval/run_eval.py`).** Command: `python -m eval.run_eval --gold eval/gold --out eval/reports/<timestamp>.json --api http://127.0.0.1:8000 --files-base-url http://127.0.0.1:8765`.

Use a local file server to serve pack files. For native API execution, bind it to loopback; when the API runs in a container and needs the host file server, bind only to the host interface reachable from the Compose network, use the firewall to restrict access, and allow exactly that configured host alias and port. Alternatively put the file server in the private Compose network. Do not expose the file server publicly. For each gold claim, call `POST /api/eval/claims` with local file URLs, poll `status_url` every 2 seconds until `ready` or `failed`, and compare the result with `eval/gold/expected.json`. The endpoint must enqueue work and return promptly; downloading and processing happen in the worker.

The harness and test data are local-only. Configure the API's eval hook with `EVAL_HOOK_ENABLED=true` for this run, and return it to `false` for ordinary deployments unless an authorized evaluator needs it. `network: true` is part of the public request contract; it does not authorize unrestricted internet fetching. Enforce the configured local URL allowlist.

Metrics written to the report:

- Field F1 per field (precision, recall, F1)
- Payable-amount absolute error and percentage error per claim, plus median and P90
- Decision accuracy (exact match on `approve`, `partial`, `reject`, `query`)
- Fraud flag precision and recall per flag type
- Latency per stage (from job timestamps) and median and P90 end-to-end
- Estimated cost per claim (model tokens times configured price, plus OCR compute time times configured rate)
- Policy version and git commit hash

Acceptance: running the harness twice on the same commit with the same policies and deterministic/local model settings produces identical decisions and payable amounts. Field values may differ only if a configured local model is nondeterministic, in which case the harness records the model/version, temperature 0, and seed where supported. The report must also include cost configuration and wall-clock stage latency; local inference cost may be reported as configured estimated cost or explicitly `0` for a no-model run, not omitted.

**E2. Separation check.** A test scans `src/` and fails if any file contains the string `eval/gold` or imports from `eval`.

---

## 8. Phase F: Officer workbench

**F1. Eval hook (`api/eval_hook.py`).** Mount only when `EVAL_HOOK_ENABLED=true`. Otherwise these routes return `404`. Require configured local data roots and a valid `PUBLIC_API_BASE_URL`; keep the API itself bound to loopback in local development unless an explicit deployment bind address is supplied.

`POST /api/eval/claims`: body `{"claim_id", "policy_number", "files": [url...], "network": true}`. Returns `{"status_url": "<absolute url>"}` with HTTP `202`.

`GET <status_url>`: returns `{"status": ..., "result": ...}`. Map internal states as follows: `queued` and `awaiting_resubmission` map to `queued`; active pipeline work maps to `processing`; completed adjudication maps to `ready` as soon as a complete recommendation exists, including a `query` recommendation awaiting an officer. Human review, a core submission, and core reconciliation must not keep an already-computed eval result in `processing`. Map terminal pipeline failures to `failed` with no result. Never present an incomplete result as `ready`.

The `result` object must contain exactly these four keys: `decision` (one of `approve`, `partial`, `reject`, `query`), `payable_amount` (JSON number when a defensible amount is available, otherwise `null`; this also applies to `query`), `fields` (exactly `patient_name`, `admission_date`, `discharge_date`, `diagnosis`, `total_billed`, with `null` for unavailable values), and `fraud_flags` (array of strings from `duplicate_bill`, `impossible_dates`, `total_mismatch`, `name_age_mismatch`). No internal database fields, citations, query reason codes, or tamper flag may be added to this response shape.

Note: `tamper_or_quality` is not in the required vocabulary. Keep it in the workbench and the internal data, but exclude it from the eval hook's `fraud_flags` array. Document this in the README.

Acceptance: a contract test submits a gold claim and validates the response against the JSON schema derived from the brief.

**F2. Routes.** `GET /workbench/queue` (filters: status, age, policy; sort: oldest first by default). `GET /workbench/claims/{id}` (fields with provenance labels, page images with bounding-box overlays, policy citations, calculation steps, flags). `POST /workbench/claims/{id}/actions` with body `{"action": "approve|reject|query|override|request_resubmission|accept_field|correct_field", "reason": "string"}`. `reason` is required for `override`, `reject`, `correct_field`, and `request_resubmission`.

**F3. Authentication and roles.** Roles: `officer`, `senior_officer`, `operations`, `admin`. Officers act on claims assigned to them. Overrides require `senior_officer`. Implement session-based login with password hashing (`argon2-cffi`). Store no passwords in plain text.

Use secure, HTTP-only, same-site session cookies; rotate session identifiers after login; expire idle and absolute sessions; protect state-changing browser actions against CSRF; and rate-limit login attempts. Escape rendered document text and do not serve stored files by guessable object key: check claim authorization before returning a page image or original file. Provide an explicit first-run local admin bootstrap flow that reads a password from an environment variable or interactive prompt, hashes it, and refuses a default/empty password. Do not seed a known password into the database or log the supplied password.

**F4. Source highlights.** The claim view overlays boxes from `field.bbox` on the page image. Clicking a field scrolls to and highlights its page.

**F5. Metrics page.** `GET /workbench/metrics` shows median and P90 time in queue, time awaiting officer action, and counts by decision and by reason code, all computed from the job and audit tables.

**F6. Provenance labels.** Each value shows one of `Extracted`, `Inferred`, `Calculated`, `Entered by officer`, with a tooltip naming the source.

Acceptance: an end-to-end test logs in as an officer, opens a `query` claim, corrects a field with a reason, approves the claim, and confirms the audit trail contains the correction and the decision, each with actor and timestamp.

---

## 9. Phase G: SOAP adapter

**G1. Client (`soap/client.py`).** Default to `SOAP_MODE=mock`: run a local SOAP-compatible mock server in Compose from a checked-in, non-sensitive WSDL/fixture set. The mock must model multi-second latency, expiring sessions, transient faults, business rejections, and status queries deterministically, with test controls for each case. Build the production adapter with `zeep`; read `SOAP_WSDL_URL` and `SOAP_ENDPOINT` from configuration and set a timeout of 15 seconds per call. The actual insurer WSDL, URL, credentials, and operation mappings are deployment placeholders until supplied by the system owner. Do not call the contest-hosted sandbox as part of normal setup, unit tests, or default acceptance checks.

**G2. Session (`soap/session.py`).** Store the session token in memory with its expiry time. Before each call, check the expiry with a 30-second margin. On a session fault, re-authenticate once and retry the call. If re-authentication fails, raise `CORE_SESSION_FAILED`. Keep session state isolated per configured core account/process and never persist or log the token.

**G3. Submission.** Idempotency key: `sha256(claim_id + decision_version + payable_amount + decision)`. Before sending, check `submission` for that key. If a row exists with status `accepted`, return it without sending. If a row exists with status `pending`, do not send; mark it for reconciliation.

Retry policy: transient errors (timeouts, connection errors, HTTP 5xx, SOAP server faults flagged as temporary) retry up to 3 times with the backoff from `config/queue.yaml`. Business rejections (SOAP faults with a non-temporary code) do not retry and are recorded.

Log the request correlation ID and response status. Do not log the body of either the request or the response. Persist only the minimum response data required for reconciliation, protected as claim data.

**G4. Reconciliation (`soap/reconcile.py`).** A local worker scheduler runs every 5 minutes and checks submissions in `pending` older than 2 minutes. It queries the configured core adapter for the claim's status and compares it with the submitted decision. Mismatches create an officer task and a `flag` with `check_id: "core_mismatch"`. In mock mode, use fixture-driven status responses and clearly identify the result as simulated.

Acceptance tests in `tests/contract/test_soap.py` run against the local mock by default: submit a decision, submit the same decision again and confirm only one record is created, simulate an expired session and confirm re-authentication, simulate a timeout and confirm the retry uses the same idempotency key, exercise a non-retryable business rejection, and reconcile a matching and mismatching status. A separate real-core smoke test may be enabled explicitly with `SOAP_MODE=external` and deployment-provided placeholders/credentials; it is never required for local CI and must be skipped when not explicitly enabled.

---

## 10. Phase H: Change request (after 23 Dec, 10:00 AM)

Do not start this phase until the change request is received.

**H1. Intake.** Save the portal's change request verbatim to `docs/changes/CR-001.md`. Do not paraphrase it. List every requirement from it in a table with its expected test.

**H2. Policy version.** Create `policies/{policy}/v2/rules.yaml` for each affected policy. Copy v1, then apply the change. Leave v1 untouched so existing claims re-run against their original version.

**H3. New claim type.** Add a `claim_types` entry in `rules.yaml` with the required document list. If the type needs a document the pack does not include, record it as a `DOCUMENT_TYPE_UNKNOWN` query reason and state this in the changelog.

**H4. New co-pay rule.** Add a rule under `copay` or as a new rule entry with its own `rule_id`, following the schema in C2. Add it to the engine only if the schema cannot express it. Every new engine branch needs a unit test.

**H5. Tests and evals.** Add unit tests for every new rule. Add gold-set expectations for the new claim type if the change request supplies examples, and record them in `eval/gold/expected.json` with a changelog note. Rerun the full eval. Existing claims must produce the same decisions as before unless the change request explicitly changes them. Record any difference in the changelog with the reason.

**H6. Changelog.** Append to `CHANGELOG.md`: date, change request ID, summary, policy versions affected, rules added or changed, tests added, eval results before and after.

Acceptance: the eval report shows no unexplained decision changes on existing gold claims.

---

## 11. Phase I: Hardening and submission

**I1. Docker Compose.** Provide a complete local stack: `api`, `worker`, `postgres`, `minio`, and `soap-mock`. `api` and `worker` share one Dockerfile. Pass only `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_CHAT_DEPLOYMENT`, and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` to the application, sourced from an ignored `.env` or the secret manager; do not pass them to the file server. Use named local volumes for PostgreSQL and MinIO; do not publish their ports beyond loopback for local development. Keep claim services on a private Compose network, configure health checks and dependency readiness, and do not expose object-store or model credentials in logs.

`GET /healthz` returns `200` only when the database and selected object-store backend are reachable. Include readiness for the worker and local SOAP mock in an operations/readiness endpoint, but do not make a missing optional local LLM fail health. `docker compose up --build` must work from a clean clone after the documented local placeholders are copied/configured. Provide a one-command shutdown, and document how to preserve or remove local test volumes without deleting user claim data accidentally.

**I2. README.** Document: purpose, architecture summary, local prerequisites (Python/PyMuPDF or Docker Compose; no model credentials required to start), setup/teardown steps, environment variables (names and purpose; no real values), how to bootstrap the first local admin safely, how to run tests, how to run the local eval harness, how to enable the eval hook, how to select the local SOAP mock, data residency statement, local-only credential warning, known limitations (including tamper detection and visual-extraction quality), and the CHANGELOG link. State clearly that the mock SOAP response is simulated and is not evidence of delivery to the real core.

**I3. Final checks.** Run in this order and fix any failure before continuing:

1. `ruff check src tests eval` (no errors)
2. `pytest tests/unit` (all pass)
3. `pytest tests/contract` (all pass against local SOAP mock; no internet required)
4. `python -m eval.run_eval --gold eval/gold --out eval/reports/<timestamp>.json --api http://127.0.0.1:8000 --files-base-url http://127.0.0.1:8765` (report written locally)
5. `docker compose up --build` followed by `curl http://127.0.0.1:8000/healthz` (returns 200)
6. Secret scan: `git grep -i -E "password|secret|api_key" -- ':!.env.example'` returns no real values

**I4. Repository.** Create a public GitHub repository after the brief is unlocked. Push the main branch. Confirm that `.env` is not tracked and that the gold set is in the repository only if the brief permits it.

**I5. Submission.** Before 11:59 PM IST on 27 Dec 2026, submit the repository URL and confirm the README instructions work on a clean clone.

---

## 12. Definition of done

The build is complete when all of the following are true:

- Multi-file intake runs asynchronously, with visible progress and bounded retries.
- Every page has a quality score, band, and handling as specified in `ARCHITECTURE.md` section 3.8.
- Every decision is either a fully cited payable calculation or a `query` with reason codes.
- Every payable line shows its rule, calculation, and clause reference.
- Fraud flags are produced for the four required types with evidence, and tamper flags are kept internal.
- Officers can approve, reject, query, override, or request resubmission, and each action is audited.
- SOAP submissions are idempotent, retried safely, and reconciled.
- The eval hook matches the brief's contract exactly and is off unless enabled.
- The change request is implemented with a changelog and no unexplained changes to existing claims.
- The README, `.env.example`, and tests let a reviewer run the system from a clean clone.
- The default end-to-end setup and test suite use only local services; all real service URLs, credentials, and model endpoints remain explicit deployment placeholders.
- No claim documents or derived claim content leave the local/approved India processing boundary.

---

## 13. Stop conditions

Stop and report to the human owner if any of these occur:

- A requirement conflicts with this guide or with `ARCHITECTURE.md`.
- Credentials appear in source control or in logs.
- Any vendor or service would process claim data outside India.
- The change request contradicts the existing policies in a way that cannot be resolved by versioning.
- The eval harness shows decision accuracy below 70% after the first full run, which indicates a design problem rather than a tuning problem.
- A local mode attempts an undeclared external network connection, or a configured service cannot be verified as remaining inside the approved India boundary.
