# Starr ClaimLens — Copilot Agent Implementation Instructions

## Role and Goal

You are enhancing Starr ClaimLens, a FastAPI health-insurance claims copilot for claims officers. It has:

- An embedded HTML/JS workbench in `copilot/main.py`.
- SQLite in WAL mode.
- An in-process worker.
- Argon2 authentication and CSRF protection.

Today it extracts claim facts poorly from the scanned sample pack, has no plan rules, runs fraud checks on only one intake path, shows fabricated confidence scores, and has only an in-process SOAP mock.

Take it to a working state in which:

- All 60 sample claims are read on the server (OCR-first).
- Each claim is priced deterministically against the plan printed on the member's policy card, with every deduction citing a verbatim policy clause.
- Every intake path runs the same fraud and consistency checks.
- Approved decisions are handed to a SOAP core system through an idempotent, retrying, reconciling adapter. Use a local stand-in core when the insurer sandbox is unreachable.
- The officer UI explains each claim in plain, claim-specific language, including a bilingual (English/Hindi) claimant letter.

Work in the order of the sections below. After each section, run pytest and keep the suite green. Write tests as you go.

## Non-Negotiable Constraints
* Money is `Decimal` everywhere, rounded to the paisa with `ROUND_HALF_UP`. Never use floats for amounts.
* The gold set never touches runtime. `gold_set_20.json` and the expected answers must not be read by any runtime path, loader, or rule. They are for evaluation only.
* Never invent facts. If a value is not on the documents or in the core system, it is `None` and the text says so.
* The policy start date is not printed on any member document. Do not fabricate one.
* A missing value becomes a reason code that routes the claim to query.
* Keep the evaluation hook exactly as specified: `POST /api/eval/claims`, enabled by an environment flag.
* **XSS-safe UI:** Build DOM with `textContent` / `createElement`. No `innerHTML` with data. In server-rendered HTML, escape every value with `html.escape`.
* No secrets in git. Credentials live in `.env` (gitignored). `.env.example` carries names only, no values.
* Do not contact the external SOAP sandbox during setup or tests, or without the owner's approval.
* Python 3.12 (`requires-python >= 3.12`). Nested same-quote f-strings are allowed.
* Know the HTML templating rules in `main.py`:
  * The CSS is a plain triple-quoted string: use single braces `{ }`.
  * The page HTML/JS is an f-string: double every literal `{{ }}`.
  * Check this before editing either.
* Never approve a claim in testing without re-reading its current recommendation first. A background re-evaluation can change it.

## Data Facts (Verified on the Pack)

Design around these facts:

* No text layers. Every page is a scan or phone photo. Some photos are skewed.
* Documents per claim:
  * Always a policy card, a bill, a discharge summary, and a prescription; sometimes a lab report.
  * The policy card shows Member, Policy No, Plan, DOB, and Sum insured.
  * Six discharges carry `"History: road traffic accident..."` (accident exemption).
* Bill tables are offset: the amount column sits about half a row below the descriptions. The TOTAL value can sit above its label. The "Amount" header can come before "Particulars".
* OCR quirks:
  * Comma decimals such as `15,000,00`.
  * `"Diagnosis"` with a semicolon.
  * Glued inline labels such as `Patient:Venkat PillaiCollected:...`.
  * Confusable letters in names (`I/l/1`, `m/rn`, `0/o`).
* GSTIN state code is `27` on every bill. It is not a fraud signal.

### Known Anomalies the Checks Must Catch

| Anomaly | Claims |
| --- | --- |
| Duplicate bills within a claim | CLM007, 019, 024, 026, 032, 033, 036, 040, 043, 044, 048, 059 |
| Duplicate bills across claims | CLM004/CLM032, CLM021/CLM056 |
| Stated total differs from sum of lines | CLM008, CLM041 |
| Name/age mismatch across documents | CLM023, CLM049 |
| Discharge before admission | CLM016 |
| Amount in a different font (possible tampering) | CLM033 |

### Policy Terms (From the Three Policy PDFs)

| Plan | Room limit (normal / ICU) | Cataract cap per eye | Co-pay |
| --- | --- | --- | --- |
| Smart | 1% / 2% of sum insured per day | ₹40,000 | 10% at age ≥ 61 |
| Family | ₹6,000 / ₹12,000 per day | ₹35,000 | None |
| Senior | ₹5,000 / ₹10,000 per day | ₹30,000 | 20% on all claims |

Common to all plans:

* **§4.2:** Proportionate deduction applies to room, ICU, nursing, doctor visit, surgeon, anaesthetist, and OT. Pharmacy, implants, consumables, and diagnostics are not reduced.
* **§5.1:** Non-payables: admission kit, toiletries, attendant charges, documentation charges, gloves, diet charges for attendant, telephone charges, and cosmetic charges.
* **§3.1:** 30-day initial waiting period for illness (accidents exempt).
* **§3.2:** 24-month waiting period for cataract, inguinal hernia, knee replacement, hysterectomy, and kidney stones/renal calculi.
* Co-pay is applied after sub-limits.

## 1. OCR-First Extraction (`copilot/ocr.py`)

* **PDF rendering:** Use `pypdfium2` at 200 DPI when PyMuPDF is unavailable. PyMuPDF may not be installable. Keep the PyMuPDF branch.
* **Local OCR engine:** RapidOCR with onnxruntime. Its PP-OCR ONNX models are bundled in the wheel, so it runs offline on CPU at about 1 second per page.
* Make it a lazily created, lock-guarded singleton.
* `OCR_LOCAL_ENGINE` selects the engine (default `rapidocr`; `off` disables it).
* Convert OCR boxes to tokens: each token has text, confidence, a page-normalised bbox, and a deskewed centre.
* Skew is the median angle of long quads.
* Rotate centres back by that angle.
* Group tokens into rows.
* **Weak-page rule:** A page is weak if it has no lines, fewer than 3 lines, a mean confidence below `min_conf + 0.15`, or more than 25% of its lines below 0.6.
* Send a page to the existing vision fallback only when it is weak and a vision extractor is configured. Leave the vision/LLM code itself untouched.
* Engine string: record it as `pypdfium2` plus `+rapidocr` and/or `+llm-vision`.
* **Storage:** Persist OCR per file as JSON: `{"pages":[{"page","text","line_provenance":[{"line","text","bbox","center","confidence","row"}]}]}`. Use it in upload, re-evaluate, add-documents, and the loader.
* Dependencies in `pyproject.toml`: `rapidocr>=3.4,<4`, `onnxruntime>=1.18,<2`, `pypdfium2`, `pillow`, `python-multipart`.

## 2. Structured Extraction (`copilot/structured.py`)

### Pages

- Build `Token` objects (with `cy` from the deskewed centre).
- `pages_from_documents`.
- `classify_page` returns `bill`, `discharge`, `policy_card`, `prescription`, or `lab_report`.

### Labels and Values

- Pair labels with values by geometry, using a row tolerance relative to text height (`0.6 × height`).
- Normalise `;` to `:`.
- Split glued inline labels, but only before known labels.

### Normalisers

- `parse_money`: fix comma decimals.
- `parse_date`.
- `clean_name`: fold confusable letters.
- `clean_diagnosis`: strip the ICD code; output e.g. `"Dengue fever"`.
- `categorise` (line category), `parse_room` (type, rate per day, days), `age_on`.

### Bills (`parse_bill`)

- Pair the left description column with the right amount column by order.
- Find the total as the nearest right-column amount to the TOTAL label, within `2.5 × text height`.
- Fall back to text-only parsing when geometry fails.
- If exactly one amount is unreadable, infer it from the stated total and mark it `AMOUNT_UNREADABLE_INFERRED_FROM_TOTAL`.
- Flag `BILL_ROWS_UNPAIRED` when rows can't be paired.

### Claim Extraction (`extract_claim(documents, hashes)`)

- De-duplicate bills by bill number or row signature, counting each bill once.
- Field priority: discharge, then bill, then card.
- `policy_context`:
  - `plan_name`, `member_dob`, `sum_insured`, `member_name`, `card_policy_number`, `member_age` (at admission).
  - `room_type`, `room_rate_per_day`, `room_days`.
  - `history`, `accident`, `procedure`, `diagnosis_code`.
  - `policy_start_date=None`.
- Cross-document findings: name, age, dates.
- Per-bill total checks (stated vs. line sum).
- Quality signals: amount confidence below 0.9, or an inferred amount.
- Return details with these keys: `extractor="structured-ocr/v2"`, `fields`, `lines` (each line carrying evidence file/page/bbox/line), `observations`, `policy_context`, `pages`, `bills`, `duplicate_bills_within_claim`, `total_checks`, `quality_signals`.
## 3. Plan Rules (Schema v2)

### Clauses

`scripts/build_policy_clauses.py` generates `policies/<plan>/v1/clauses.json` from the PDFs. Store each clause verbatim and whitespace-normalised, with `source_sha256`.

### Rules Files

One `policies/{smart,family,senior}/v1/rules.yaml` per plan, containing:

- `plan_names` (as printed on the card) and `coverage_clause`.
- `room_rent`: normal/ICU limit as a percent of sum insured or per day, `linked_charge_groups`, the room clause, and the proportion clause.
- `claim_sub_limits` (cataract, per eye; doubled for "bilateral" or "both eyes").
- `copay`: percent and minimum age.
- `waiting_periods`: `initial_30_days` (applies to all illness, excludes accidents) and `specific_24_months` (listed diagnoses).
- `accident_keywords` and `non_payable_items`.
### `copilot/plan_rules.py`
Dataclasses, a loader that resolves clause sections into quotes, and `plan_for_name` (letters-only match).

`adjudicate_plan(facts, plan)` order:

1. **Waiting periods.** A listed diagnosis with no start date adds `POLICY_CONTEXT_UNAVAILABLE:waiting_period:<name>`. Admission inside the period rejects the claim.
2. **Room limit.** Use the daily rate, or room total ÷ days, against the ICU or normal limit.
3. **Per line.** Apply exclusions, then the room proportion to linked groups.
4. **Claim sub-limit.**
5. **Co-pay.**
6. Allocate the payable back to lines (cents must reconcile) and write a `line_payable` step with a reason for every line.
7. **Decision:** query if there are any reasons or no payable; reject if 0; approve if payable ≥ billed; otherwise partial.
8. Every calculation step carries its `clause_ref` (document, page, section, quote).
## 4. One Shared Evaluator (`copilot/evaluate.py`)

`evaluate_claim(claim_id, policy_number, documents, hashes, files=None, record_fingerprints=True)` returns `(result, details, decision)`.

- Use it in the worker, manual upload, re-evaluate, add-documents, and the pack loader. Previously the upload path returned `flags=[]`.
- `EXTRACTOR=legacy` falls back to the old pipeline.
- Flags, each with a plain-English summary and evidence:
  - `name_age_mismatch`
  - `duplicate_bill`: within the claim, across claims, or an exact `sha256` match. Cross-claim detection uses a new `bill_fingerprints(claim_id, fingerprint=letters(hospital)|bill_no, _)` table.
  - `total_mismatch`
  - `impossible_dates`: discharge before admission, a future date, a stay over 365 days, or a bill dated before discharge.
  - `possible_tampering` (severity: quality).
- Policy resolution:
  - Choose the plan from the plan name on the card.
  - Raise `POLICY_NUMBER_MISMATCH` when the card and claim numbers differ, comparing them OCR-tolerantly (`O→0`, `I/L→1`).
- Details also carry: `policy {plan, plan_name, version, sha256, unresolved_rules, citations}`, `reason_codes`, `calculation_steps`, and `adjudication_payload`. The payload's citations are limited to the sections actually used.
- **Pitfall:** When replacing old helpers, remove every reference to old local variables. A stale `facts.lines` crashed re-evaluate and add-documents. Add a regression test for `_reevaluate_stored_claim`.
- **Pitfall:** Cross-claim duplicates depend on load order. The first claim of a pair is flagged only when it is re-evaluated after the second has been recorded.
## 5. Sample-Pack Loader

`scripts/load_claims_pack.py [--replace] [claim ids...]` reads `claims_index.json` and `claims/`, runs real OCR and `evaluate_claim`, and writes to the DB. It never reads the gold set.

Expected result: all 60 claims load in about 5 minutes, every plan maps, and every core field is extracted.
## 6. Workbench Claim Panel (`selectClaim` in `main.py`)

### Security

Replace every `innerHTML` sink (flag banner, citation box, file names) with DOM building (`textContent` / `createElement`).

### Panel Sections (Top to Bottom)
- A flag list with summaries.
- Rationale.
- Reason chips, with human labels for every code, including `POLICY_CONTEXT_UNAVAILABLE:*`, `DUPLICATE_BILL_ACROSS_CLAIMS`, `POLICY_NUMBER_MISMATCH`, `AMOUNT_UNREADABLE_INFERRED_FROM_TOTAL`, `POSSIBLE_TAMPERING_OR_POOR_SCAN`, `DOCUMENT_MISSING:*`, and `CORE_POLICY_MISMATCH:*`.
- A Plan & member context grid: plan, rules version, member, age, sum insured, card policy number, room, diagnosis, procedure, accident, policy start date with its source, and core policy status.
- A payable waterfall built from `calculation_steps`: billed → non-payables → room proportion → waiting period → sub-limit → co-pay → payable.
- A bill-line table: item, category, billed, payable, why, OCR confidence (highlighted below 90%).
- The clauses applied, quoted verbatim.
### Full View

* Replace the fabricated document scores (hard-coded 0.96/0.84/0.78 bases with fixed penalties) with the OCR engine's own per-line confidence: mean, count below 0.90, lowest, and per page.
* Label the engines truthfully.

## 7. SOAP Core Integration (`copilot/soap.py`)

### Modes
* `SOAP_MODE=mock`: the existing in-process simulation. Keep it, and keep its tests.
* `SOAP_MODE=http`: the SOAP 1.1 adapter.
* Any other value raises `SOAP_MODE_UNSUPPORTED`.
### `CoreClient`

* Configured by `SOAP_ENDPOINT`, `SOAP_USERNAME`, `SOAP_PASSWORD`, `SOAP_TIMEOUT_SECONDS`, `SOAP_MAX_ATTEMPTS`, and `SOAP_BACKOFF_SECONDS`. Accepts an injected `httpx.Client` for tests.
* Builds envelopes (`CorrelationId` and `SessionToken` in the SOAP header).
* Parses safely with `defusedxml` (add `defusedxml>=0.7,<1` to the dependencies).
* Sessions are created on demand, renewed early, and re-created when the core returns `SESSION_EXPIRED` or `INVALID_SESSION`.
* Retries are bounded, with exponential backoff and jitter, for timeouts, transport errors, HTTP 502/503/504, and transient faults. `AUTH_FAILED`, validation errors, `IDEMPOTENCY_CONFLICT`, and `POLICY_NOT_FOUND` are not retried.
* **Logging:** Record operation, correlation ID, HTTP status, and elapsed ms. Never log credentials, tokens, or bodies.
* Operations: `submit_decision`, `claim_status`, `get_policy`.
### Outbox

* In HTTP mode, `submit()` inserts a pending row and returns immediately; the officer's request never waits on the core.
* Decision version = the claim's highest version + 1.
* Idempotency key = `sha256(f"{claim_id}:v{version}")`.
* Re-submitting the same decision and amount reuses the existing row.
* `deliver_pending()` sends due rows.
* **Success:** Mark accepted and store the core reference. A duplicate acknowledgement is recorded as `DUPLICATE_ACK`.
* **Retryable failure:** Schedule the next attempt with backoff, up to 8 attempts.
* **Terminal failure:** Mark failed and write a `core_submission_failed` audit event.
* `refresh_core_status()` polls accepted rows until the core reaches `APPROVED`, `REJECTED`, `HELD`, or `PAID`.
* It compares the status (`approve` → `APPROVED`, `reject` → `REJECTED`), the decision version, and the payable.
* A difference is stored in `discrepancy` and written once to the audit as `core_mismatch`.
* `reconcile(claim_id)` returns the stored state, including `matches` (`null` until the status is final).
### Schema


Additive `ALTER TABLE soap_submissions` migrations in `database.init_db`: `attempts`, `next_attempt_at`, `last_error`, `core_reference`, `core_status`, `core_payable`, `reconciled_at`, `discrepancy`.

### Policy Master Cache

* New table `core_policies(policy_number PK, lookup_status, plan_name, member_name, member_dob, sum_insured, start_date, end_date, policy_status, simulated, correlation_id, fetched_at)`.
* `sync_policies()` fetches missing or stale policies (older than 24 h), stores `not_found` results, then re-evaluates each affected ready claim with `reevaluate_from_store()`, which uses the stored OCR JSON and does not re-run OCR. It skips claims with human-corrected fields and writes an audit entry with the before/after decision.
### Merging Core Data into the Evaluator


`apply_core_policy()` in `evaluate.py` runs before plan resolution, reads only the cache (no network), and:

* Sets `policy_start_date` with `sources.policy_start_date="core"`.
* Fills gaps in the card's values and removes the matching `POLICY_CONTEXT_UNAVAILABLE:*` code.
* Raises `CORE_POLICY_MISMATCH:<field>` when the card and core disagree.
* Raises `POLICY_INACTIVE_IN_CORE`, `POLICY_NOT_FOUND_IN_CORE`, and `ADMISSION_BEFORE/AFTER_POLICY_*`.
* Stores `details.core_policy`.
### Background Thread and Wiring

* `start_integration()` / `stop_integration()` are started from the FastAPI lifespan in HTTP mode only. The thread loops `deliver` → `refresh` → `sync` every `SOAP_POLL_SECONDS`.
* `GET /workbench/core/status` returns outbox counts, policy-cache counts, unresolved discrepancies, and whether the thread is alive.
* The officer approve route must allow both mock and HTTP modes. It previously refused anything except mock.
### Tests (In-Process Stand-In, Zero Latency, Faults Injected per Test)


* WSDL is served.
* The same key returns the same core reference; a key reused with a different payload raises a conflict.
* An expired session is renewed transparently.
* Bad credentials are not retried.
* A 503 is retried within the call.
* A lost response followed by an outbox retry stores one core row and gets a duplicate acknowledgement.
* Reconciliation reaches `APPROVED`; a `HELD` claim surfaces a discrepancy and an audit event.
* A policy sync drives a waiting-period rejection.
* A card/core disagreement goes to query.
* An unknown policy is cached as `not_found`.
## 8. Dummy SOAP Service (Local Stand-In for the Insurer Sandbox)
Build this when the insurer sandbox is unreachable. For example, a corporate web proxy may block d1zpa9eaxy19y4.cloudfront.net. Do not try to bypass such a block.

### Package and Run Command

* Package: `soap_mock/` (`__init__.py`, `server.py`), a small FastAPI app.
* Run: `uvicorn soap_mock.server:app --host 127.0.0.1 --port 8081` (localhost only).

### Endpoints

* `GET /?wsdl` and `GET /soap?wsdl`: a WSDL 1.1 document/literal description for namespace `urn:starr:core:v1`, with the request's own URL as the address.
* `POST /` and `POST /soap`: SOAP 1.1 envelopes, parsed with `defusedxml`. Faults return HTTP 500 with a `<core:ErrorCode>` in the fault detail.

### Operations

| Operation | Behaviour |
| --- | --- |
| `Login(Username, Password)` | Returns `SessionToken` and `ExpiresInSeconds`. Credentials come from `MOCK_SOAP_USERNAME` / `MOCK_SOAP_PASSWORD` (defaults are the sandbox credentials from the brief). Wrong credentials raise `AUTH_FAILED`. |
| `SubmitClaimDecision(ClaimId, PolicyNumber, DecisionVersion, Decision, PayableAmount, IdempotencyKey)` | Idempotent on the key. A repeat returns the same `CoreReference` with `Duplicate=true`. The same key with a different payload raises `IDEMPOTENCY_CONFLICT`. Missing fields raise `VALIDATION_FAILED`. |
| `GetClaimStatus(ClaimId)` | `RECEIVED` until `MOCK_SOAP_SETTLE_SECONDS` (default 20) have passed, then `REJECTED` for reject decisions, `HELD` with reason `SUM_INSURED_EXCEEDED` when payable exceeds the policy's sum insured, otherwise `APPROVED`. Unknown claims raise `CLAIM_NOT_FOUND`. |
| `GetPolicy(PolicyNumber)` | Answers from the JSON policy master. Unknown policies raise `POLICY_NOT_FOUND`. |

Every operation except `Login` needs a valid session token in the SOAP header. An expired token raises `SESSION_EXPIRED`; an unknown token raises `INVALID_SESSION`.

### Realism Controls (Environment Variables)

| Variable | Default | Effect |
| --- | --- | --- |
| `MOCK_SOAP_MIN_LATENCY` / `MOCK_SOAP_MAX_LATENCY` | 2 / 6 s | Random delay on every call |
| `MOCK_SOAP_SESSION_TTL` | 120 s | Session lifetime |
| `MOCK_SOAP_FAULT_RATE` | 0.1 | Share of calls that return HTTP 503 |
| `MOCK_SOAP_LOST_RESPONSE_RATE` | 0.05 | Share of submissions that are committed, then answered with HTTP 504 (proves idempotent retry) |
| `MOCK_SOAP_DB` | `data/soap_mock.sqlite3` | Persistence, so a restart keeps submissions |
| `MOCK_SOAP_POLICIES` | `data/soap_mock_policies.json` | Policy master file |

### Policy Master Seed

`scripts/seed_soap_mock_policies.py [--start-dates dates.json]` builds the policy master from policy cards already extracted into the claims DB: `PolicyNumber`, `PlanName`, `MemberName`, `MemberDob`, `SumInsured`, `Status=ACTIVE`.

* `StartDate` is left empty unless a file of real start dates is supplied. Never generate synthetic start dates silently; they would change waiting-period decisions.
* Write the file under `data/` (gitignored).

### Bring-Up Sequence

```bash
.venv/bin/python scripts/load_claims_pack.py --replace          # 60 claims through OCR + evaluator
.venv/bin/python scripts/seed_soap_mock_policies.py             # policy master from the cards
MOCK_SOAP_DB=data/soap_mock.sqlite3 MOCK_SOAP_POLICIES=data/soap_mock_policies.json \
  .venv/bin/uvicorn soap_mock.server:app --host 127.0.0.1 --port 8081 &
curl --noproxy '*' 'http://127.0.0.1:8081/soap?wsdl' | head     # WSDL is served
```

```env
# .env (gitignored):
#   SOAP_MODE=http
#   SOAP_ENDPOINT=http://127.0.0.1:8081/soap
#   SOAP_USERNAME=<sandbox user from the brief>
#   SOAP_PASSWORD=<sandbox password from the brief>
#   SOAP_SIMULATED_CORE=true
#   SOAP_POLL_SECONDS=10
```

```bash
set -a && . ./.env && set +a && .venv/bin/uvicorn copilot.main:app --host 0.0.0.0 --port 8000
```

### Acceptance

* `GET /workbench/core/status` shows `integration_thread_alive: true`. All policies reach `found` within a few minutes.
* To test end to end, approve a claim whose current recommendation you have just re-read and confirmed has no open flags. The submission should move `pending` → `accepted` (`RECEIVED`) → `APPROVED` with `matches: true`.
* Clean up test approvals afterwards: delete the `soap_submissions` row and the stand-in's submissions row, re-evaluate the claim, set it back to ready, and add a `decision_reset` audit entry. The audit table is append-only; never edit it.
* Update `.env.example` with variable names only, and add a README section.
## 9. Claim-Specific Narratives (`copilot/narrative.py`)
Write a pure module that produces plain text from result and details only: no model calls, no invented numbers. Callers escape it.

### Helpers and Data Access

* `inr()` uses Indian digit grouping (₹50,00,000).
* `ClaimView` gives access to fields, context, bills, steps, and flags.
* `deductions()` totals each type of cut from the calculation steps.

### Outputs

* `executive`: four paragraphs plus next steps:
  1. Who, what plan and sum insured, which hospital, the dates and nights, the diagnosis and procedure, and any accident.
  2. Billed versus allowed, with every deduction and its section (non-payables §5.1 naming the items; room proportion with the rate vs. the limit and the % paid; sub-limit cap; co-pay %).
  3. Verification: the number of checks passed, plus each open item in officer wording.
  4. The recommendation. When documents disagree on name or age, do not mix values from different documents in the first paragraph.
* `checks`: 12 items, each with a status (pass / fail / warn / pending / info) and the actual values compared: documents received, OCR quality, same patient on every document, age consistent, dates plausible (state the dates), bill arithmetic, duplicate bills, alteration/scan quality, policy number vs. card, plan identified, core policy record, and waiting periods.
* `issues`: one entry per open problem, with officer text, claimant text in English and Hindi, and a next step. Claimant text must never expose other claim numbers or fraud wording.
* `documents` and `sources_summary`: per document, its type, pages, engine, mean confidence, what it was used for, and its lowest-confidence lines to "check by eye". The full view passes in each file's `low_lines` (below 0.9).
* `lines`: per row, billed, payable, reason, OCR confidence, and source (file p./L). Paragraphs cover the bill total check, a category breakdown, the reductions, and the low-confidence amounts.
* `policy`: an intro (plan read from which card file, rules version, wording hash) and a rule table (rule, §clause, what the policy says, what this claim shows, outcome) for coverage, room limit, non-payables, each sub-limit, co-pay, and each waiting period (passed / pending / not applicable / not checked), plus citations.
* `notice`: structured letters `{subject, greeting, paragraphs, deductions, requests, closing}` in English and Hindi: approve, partial (amount and difference), reject, or query (eligible amount subject to the points below), and a "draft for officer review" closing.

### Wiring

* In the full view (`/workbench/claims/{id}/view`), use the narrative for the Executive Summary (paragraphs and next steps), the Overview & Audit summary, a "Verification Checks" panel (replacing the fixed five checks and driving the KPI counts), Source Docs & OCR, Bill Lines (the richer table), Policy Backing (rule table, core record, verbatim clauses), and the Notice Draft (two letter boxes).
* The status pill must follow the decision, so `QUERY` shows "Review required".
* `GET /workbench/claims/{id}` returns narrative: `{executive, notice, issues}`.
* The panel's rationale and Bilingual Notice Preview render the structured letter: the subject, greeting, and paragraphs as `<p>`, and only the deductions and requests as one `<ul>` each. No bullets on every line and no `- ` prefixes.
## 10. Sign-In Screen

A full-screen fixed overlay with a split layout:

* **Left:** A brand panel with a gradient and grid backdrop, animated orbs, a headline, and four feature tiles (on-server OCR, cited decisions, fraud signals, audit trail).
* **Right:** A sign-in card.
* **Card details:** Floating-label inputs, a show/hide password toggle (with `aria-pressed`), a Caps Lock warning, a submit button with a spinner and a "Signing in..." state, a shake on failure, and friendly messages for `invalid_username_or_password`, `login_temporarily_locked`, and `login_origin_invalid`, plus a network-error message.
* **Pitfall:** Capture `event.currentTarget` before any `await`; it is `null` afterwards.
* **Responsive:** The brand panel hides below 900px and respects `prefers-reduced-motion`.

## 11. Post-Login Workbench

### Queue API

`GET /workbench/queue` additionally returns `patient_name`, `diagnosis`, `total_billed`, `hospital`, `plan_name`, `flag_types`, and `open_items`.

### App Shell

* Scope all new CSS under `.app`, because the CSS is shared with the full view.
* **Dark sidebar:** Brand, nav (Claims queue, a "Needs review" shortcut, Core system, API docs, Health), and a footer with an avatar (initials), name, role, and sign-out.
* **Header:** A time-of-day greeting with the user's name and today's date, a line such as "N need your review · M ready to sign off", a "Recommendation only · officer decides" pill, Refresh, and New claim.

### Metrics and Insights

* Five metric cards, still bucket filters, each with a share-of-queue bar.
* Insight cards:
  * Recommended payout vs. billed for open claims, plus the clean ready-to-sign-off amount.
  * Top risk signals, as bars by flag type.
  * Core-system health from `/workbench/core/status`: connection state, policies synced, delivered, waiting, failed, discrepancies.

### Queue and Panel

* Queue rows: claim and patient (policy, plan, updated time-ago) · diagnosis and hospital · a decision chip with payable of billed · signal chips (or "✓ Clean", plus "N open items") · status and a confidence bar · Open →.
* Decision filter chips with counts: All, Query, Partial, Approve, Reject, Decided.
* Detail panel: sticky, with a summary strip (decision chip, payable of billed, signal count, patient, plan, and diagnosis).
* Keep every existing element ID the JavaScript relies on: `login-panel`, `workbench-split`, `queue-overview`, `metric-*`, `rows`, `queue-table`, `queue-empty`, `session-line`, `logout-btn`, `refresh-btn`, `new-claim-btn`, `queue-search`, `queue-status`, `queue-count`, the `d-*` IDs, and the upload modal IDs.
* Below 820px, the sidebar becomes a top bar.
## 12. Tests, Docs, and Verification

### Tests to Add or Keep

* `test_plan_rules`, `test_structured_extraction`, `test_evaluate_shared_path` (including the re-evaluate regression), `test_soap_http`, `test_narrative`.
* Update `test_soap` for `SOAP_MODE_UNSUPPORTED`.
* Make the PyMuPDF test `importorskip`.
* Target: 133 passed, 1 skipped.

### UI Checks

* Extract the page script and run `node --check` on it.
* Run `selectClaim` against real claim JSON in a stub DOM. The stub must throw if `innerHTML` is used.
* Render the full view for every claim with no exceptions.

### Docs

* CHANGELOG entries for each section.
* README: the OCR tier, plan rules, evaluator, loader, SOAP modes, and stand-in.
* `.env.example`: SOAP and `MOCK_SOAP_*` names, no values.

### End-to-End Expectations After Loading All 60 Claims and Syncing the Core

* Every plan maps.
* Decisions are roughly 40 query / 21 partial, because both members of each cross-claim duplicate pair end up flagged after re-evaluation.
* About 19 claims are held only for a missing policy start date.
* Every listed anomaly is flagged.

### Out of Scope (Needs the Owner's Input)

* Real policy start dates.
* The M7 change-request text (new claim type and co-pay rule).
* Connecting to the real insurer sandbox.
* AI Gateway / LLM configuration.
## Appendix: Exact UI Visual Specification (From Workbench Screenshots)

The embedded HTML/JS workbench in `copilot/main.py` must adhere strictly to the following visual design and component layout:

### Color Palette & Theme

* **Primary Brand Teal:** Deep ocean teal (`#0d6b80` / `#007c92`) for sidebar background, primary buttons (Sign in, + New claim, Confirm Recommendation), active tab underlines, and progress bars.
* **Accent Cyan:** Bright cyan (`#2ab5c8` / `#5ad1e0`) for highlighted hero text ("evidence,").
* **App Background:** Cool off-white / light slate (`#f1f5f7` / `#f4f7f9`).
* **Surface Cards:** White (`#ffffff`) with a 1px `#e2e8f0` border and rounded corners (8px–12px).

#### Semantic Badges

* **Query / QUERY (Action Req.):** Amber/orange soft pill (`#fef3c7` background, `#b45309` text).
* **Partial:** Soft blue/slate pill (`#e0f2fe` background, `#0369a1` text).
* **Risk flags** (Duplicate bill, Total mismatch, Impossible dates, Name / age mismatch, 1 Active, Review Required): Soft red/rose pill (`#fee2e2` background, `#b91c1c` text).
* **Ready / Connected (SOAP) / Clean:** Soft emerald/green dot and pill (`#dcfce7` background, `#15803d` text).

### Full Claim Detail View Tabs

`Overview & Audit` | `Source Docs & OCR (n)` | `Bill Lines (n items)` | `Policy Backing` | `Notice Draft (EN/HI)`

**Top sticky action bar:** ← Queue, Claim ID, Ready pill, Policy, Patient | Officer & timestamp, Request Clarification, Save & Override, teal Confirm Recommendation.