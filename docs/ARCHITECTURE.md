# Starr Health Claims Copilot: Architecture

**Audience:** Engineering, security, and integration reviewers
**Source brief:** `docs/Problem_Statement.md`
**Status:** Draft for review. Items marked **[Decision]** need confirmation before build.

---

## 1. Purpose and boundaries

The copilot turns a bundle of claim documents (scanned PDFs and phone photos) into a traceable recommendation that a claims officer reviews. It does not settle claims on its own.

Three rules shape every design choice:

1. **Money is calculated in code, never by the model.** Payable amounts come from a deterministic rules engine that reads policy configuration. An LLM may help locate or interpret policy wording, but its output must cite the source text and cannot set an amount.
2. **Every value has a provenance.** Each field and each calculated line records whether it was extracted, inferred, calculated, or entered by a human, along with its source file and page.
3. **Long work never blocks a web request.** Document processing and core-system calls run as background jobs through a durable queue.

Out of scope for this build: autonomous settlement, payment execution (the core system owns that), and member-facing channels.

## 2. Component overview

| Component | Responsibility | Suggested implementation |
|---|---|---|
| API service | Intake, status, officer actions, eval hook | Python 3.12, FastAPI |
| Job store and queue | Durable job state, retries, idempotency keys | PostgreSQL with `SELECT ... FOR UPDATE SKIP LOCKED` |
| Worker(s) | Run pipeline stages, scale horizontally | Same codebase, separate process type |
| Object store | Original files, page images, derived text | S3-compatible store on India-region or on-prem infrastructure (for example MinIO) **[Decision]** |
| OCR | Text from scans and photos | Tesseract for printed text; PaddleOCR as a fallback for difficult pages, both run locally |
| Vision/LLM provider | Page classification help, ambiguous field extraction, policy clause location | Model hosted in India or self-hosted open-weight model **[Decision]**, behind one internal interface |
| Extraction store | Structured facts with provenance | PostgreSQL (JSONB plus relational tables for line items) |
| Policy store | Versioned policy rules and clause index | Rules as versioned YAML in git, clause text indexed with page references |
| Rules engine | Deterministic adjudication | Pure Python module using `Decimal`, no I/O |
| Fraud/quality checks | Evidence-backed flags | Pure Python rules over extracted facts |
| Officer workbench | Queue, claim view, actions, metrics | Server-rendered pages (FastAPI with Jinja2 and HTMX) **[Decision]** |
| SOAP adapter | Session handling, submission, reconciliation | `zeep` client wrapped in a session manager |
| Audit log | Append-only record of every action | PostgreSQL table, write-only from application code |
| Eval harness | Reproducible scoring against the gold set | Separate CLI, reads gold data, never read by runtime code |

## 3. Workflow

### 3.1 Intake

1. A claim arrives through the officer portal or `POST /api/eval/claims`.
2. The API validates the payload (claim ID, policy number, file list) and creates a `claim` row plus one `job` per file in state `queued`.
3. Files are downloaded and written to object storage. The SHA-256 hash of each file is recorded, which detects duplicate uploads.
4. The API returns immediately with a claim ID and status URL.

### 3.2 Processing pipeline

Each file moves through stages. Each stage is idempotent: it is keyed by `(claim_id, file_hash, stage)` and skips work already recorded.

| Stage | Action | Output |
|---|---|---|
| Render | Split PDFs into page images; normalize rotation; grade image quality | Page images, quality score per page |
| OCR | Extract text with word-level positions and confidence | Text blocks with bounding boxes |
| Classify | Label each page as bill, discharge, prescription, ID, or other | Page type with confidence |
| Extract | Pull patient name, admission and discharge dates, diagnosis, total billed, and bill line items | Field values, each with source page, box, and confidence |
| Reconcile within claim | Merge pages into documents; detect duplicates across pages | Document groups |

Extraction uses rules and layout templates first and calls the model only for fields the rules cannot resolve. A field below its confidence threshold is stored with status `needs_review`, not discarded.

### 3.3 Adjudication

1. Load the policy version attached to the claim's policy number.
2. Identify relevant clauses. Rules that are fully encoded (room-rent limit, co-pay, sub-limits, waiting periods, excluded items) are applied directly. The model is used only to find clause text when a term is not yet encoded, and each retrieved clause is stored with its document and page.
3. The rules engine processes each bill line in order: billed amount, exclusions, proportional room-rent deduction on linked charges, sub-limits, co-pay, and final payable. Every step writes a `calculation_step` row containing the rule ID, inputs, output, and clause citation.
4. The engine returns `approve`, `partial`, `reject`, or `query`. A `query` is returned whenever evidence is missing, conflicting, or a clause could not be cited.

### 3.4 Fraud and quality checks

Checks run after extraction and before the decision is final. Each produces a flag with `check_id`, the compared values, and the affected pages. Flags are review prompts. Only an officer can confirm a fraud finding.

| Flag | Method |
|---|---|
| `duplicate_bill` | Hash match across claims, plus fuzzy match on hospital, date, and total |
| `impossible_dates` | Discharge before admission, or dates in the future |
| `total_mismatch` | Stated total differs from the sum of extracted lines beyond a rounding tolerance |
| `name_age_mismatch` | Patient name or age differs between documents beyond a similarity threshold |
| `tamper_or_quality` | Image quality score below threshold, or metadata or compression anomalies |

### 3.5 Officer review

The officer sees the queue sorted by age and status. For a claim, the workbench shows extracted fields with source highlights, policy citations, the line-by-line calculation, and flags. The officer can approve, reject, query, or override. An override requires a reason and writes an audit event containing the actor, timestamp, prior recommendation, new value or decision, and reason text.

### 3.6 Core submission and reconciliation

1. On officer approval, the adapter creates a submission record with a deterministic idempotency key (`claim_id` plus decision version).
2. The adapter ensures a valid SOAP session, submitting or re-authenticating if the session has expired.
3. The request is sent with bounded retries (for example 3 attempts with exponential backoff and jitter). Transient faults such as timeouts and 5xx responses are retried. Business rejections are not.
4. The response is stored with a correlation ID. Credentials and full document content are excluded from logs.
5. A reconciliation job later reads the claim status from the core system and compares it with the submitted decision. Mismatches open an officer task.

### 3.7 State model

A claim moves through these states: `queued`, `processing`, `ready` (recommendation available), `review` (officer assigned), `decided`, `submitted`, `reconciled`, or `failed`. The eval endpoint exposes the public subset: `queued`, `processing`, `ready`, `failed`. A `ready` response always includes a complete result. A `failed` response includes a reason code and no partial result.

### 3.8 Document quality and failure handling

This section is normative. Thresholds marked **[tune]** are starting values in `config/quality.yaml`. They are calibrated against the gold set during build days 2 and 3, and each change is recorded in the changelog.

**Page quality score (0 to 100).** Computed in the Render stage from four measures, each scored 0 to 100 and combined by weighted average (weights: sharpness 0.4, resolution 0.2, skew 0.2, contrast 0.2):

| Measure | Method | Score 100 | Score 0 |
|---|---|---|---|
| Sharpness | Variance of Laplacian | at or above 150 **[tune]** | at or below 20 **[tune]** |
| Resolution | Effective DPI of the page image | at or above 200 | at or below 75 |
| Skew | Absolute residual angle after deskew | 0 degrees | at or above 15 degrees |
| Contrast | Difference between 5th and 95th percentile of grey levels | at or above 120 | at or below 30 |

Rotation of 90, 180, or 270 degrees is corrected automatically before scoring and does not reduce the score.

**Page quality bands:**

| Band | Score | Handling |
|---|---|---|
| `good` | 60 to 100 | Processed normally |
| `low_quality` | 40 to 59 | OCR runs; every field taken from this page is capped at `needs_review` |
| `unreadable` | 0 to 39 | OCR is not used for fields; the page is marked `unreadable`; the claim receives a query reason `QUALITY_UNREADABLE_PAGE` if the page is a bill, discharge summary, or prescription |

**Field confidence.** Each extracted value's confidence is the minimum OCR word confidence across its source words, multiplied by the page quality factor (`good` 1.0, `low_quality` 0.8). Bands:

| Confidence | Field status |
|---|---|
| 0.90 to 1.00 | `accepted` |
| 0.70 to 0.89 | `needs_review` |
| below 0.70, or not found | `missing` |

Handwritten pages (classification label `handwritten`, produced by the classifier) cap all their fields at `needs_review`, regardless of score.

**Required fields.** A claim cannot reach `approve`, `partial`, or `reject` unless every required field has status `accepted`:

- For bill documents: `patient_name`, `admission_date`, `discharge_date`, `total_billed`, and at least one bill line.
- For discharge documents: `patient_name`, `admission_date`, `discharge_date`, `diagnosis`.
- For the claim as a whole: at least one bill document and one discharge document.

Fields with status `needs_review` count as unresolved for this rule, so a claim cannot be auto-decided on them.

**Consistency gate.** Before adjudication, the system compares values across documents. A conflict in `patient_name`, `admission_date`, or `discharge_date` between documents, or a `total_mismatch` flag above the rounding tolerance of 1.00 INR **[tune]**, blocks automatic decision and produces query reason `CONFLICTING_FIELD`.

**Decision outcomes for quality failures.** A claim with any unresolved required field, any `unreadable` bill or discharge page, or any conflict produces decision `query` with one or more reason codes:

| Reason code | Trigger |
|---|---|
| `QUALITY_UNREADABLE_PAGE` | A required-document page is `unreadable` |
| `QUALITY_LOW_CONFIDENCE` | A required field is `needs_review` or `missing` |
| `CONFLICTING_FIELD` | Consistency gate failed |
| `UNCITED_CLAUSE` | An applicable policy term could not be linked to clause text |
| `DOCUMENT_TYPE_UNKNOWN` | A required document type is absent from the bundle |

The `query` result is shown to the officer with each reason code, the affected page, and the field. The officer then chooses one of three actions: accept the value after checking the source page, enter a corrected value (recorded as `human` provenance with a reason), or request resubmission.

**Resubmission.** The officer's resubmission request sets the claim to `awaiting_resubmission` and records the reason. The claimant or intake team uploads replacement files through the same intake endpoint with the same claim ID. Replacement files are stored as new file versions linked to the superseded page. Only the replaced pages are reprocessed. Prior versions are kept for audit. The claim's clock continues to run, and an operations report lists claims waiting on resubmission for longer than the service-level limit. The limit and the claimant-contact process are business decisions listed in section 9.

**Tamper and authenticity checks.** The system runs these checks and nothing more:

- Exact duplicate detection by SHA-256 across all claims.
- Near-duplicate detection by perceptual hash (threshold Hamming distance 6 **[tune]**) across all claims.
- Metadata inspection for editing software markers, creation and modification timestamps that differ by more than 24 hours, and mismatched page dimensions within one document.
- A recompression check that flags images whose JPEG quantization tables differ from the other pages in the same document.

A tamper flag is a review prompt. It never changes the decision alone. The documentation and the pilot report state that a carefully altered scan is not reliably detectable with these checks, and that such cases depend on the officer.

**Failure of the pipeline itself.** A stage that fails after the retry limit (three attempts) produces a job failure with reason code `PIPELINE_STAGE_FAILED` and the stage name. The claim goes to `failed` only if a required document cannot be processed at all. Otherwise the claim proceeds with the missing document flagged as a query reason.

## 4. Data model (summary)

- **claim**: ID, policy number, status, policy version, timestamps
- **file** and **page**: hash, storage key, page number, type, quality score
- **job**: claim, file, stage, status, attempt count, next run time, idempotency key
- **field**: name, value, source page, bounding box, confidence, provenance (`extracted`, `inferred`, `calculated`, `human`)
- **bill_line**: description, billed amount, linked-charge group, source page
- **policy_version**: policy number, version, effective date, rule set hash, clause index
- **calculation_step**: claim, line, rule ID, inputs, output, clause citation
- **flag**: check ID, compared values, affected pages, status (`open`, `dismissed`, `confirmed`)
- **decision**: recommendation, version, actor, timestamp
- **audit_event**: append-only; actor, action, entity, before, after, reason, timestamp
- **submission**: idempotency key, request correlation ID, response status, reconciliation state

## 5. Requirement-to-design mapping

Each requirement from the brief is listed with the design decision and the reasoning behind it.

### M1: Discovery, architecture, rollout

Design response: this document, the pilot plan in `PROPOSAL.md`, and the metric definitions in section 7.
Rationale: a single written reference lets reviewers check boundaries and residency before any code is judged. Metrics are defined before the build so the pilot cannot be measured against moving targets.

Data residency design: all storage, OCR, model inference, logs, and backups run in India-region or on-premises infrastructure. Vendors are chosen only after confirming in writing that processing, retention, and subprocessors stay in India. Retention for raw documents and derived text is configurable and defaults to the shortest period the business approves. Support access is role-restricted and logged. Data is encrypted in transit (TLS 1.2 or higher) and at rest (AES-256 or equivalent). Secrets are read from environment variables or a secrets manager. None are stored in the repository.

### M2: Ingestion and extraction

Design response: an asynchronous pipeline with explicit stages, a Postgres-backed queue, and per-stage idempotency keys.
Rationale: OCR and model calls can take many seconds and may fail. A durable queue lets failed work resume without re-running completed stages and without duplicating records. Keying on file hash prevents the same scan from being processed twice.

Uncertainty handling: low-confidence fields are stored and flagged rather than replaced with a guess. Rationale: a visible uncertain value is safer for an officer than a confident wrong one.

Quality risks (rotation, blur, handwriting, tampering) are handled by a quality score per page that feeds both extraction confidence and the tamper check. Hindi handwriting is treated as a bonus path, so the core pipeline does not depend on it.

### M3: Policy-grounded adjudication

Design response: a deterministic rules engine over versioned policy configuration, with the model restricted to locating clause text.
Rationale: arithmetic and eligibility must be reproducible and testable. A model can produce different answers on different runs and cannot be audited the way a function can. Restricting the model to clause location means every rule the engine applies traces to written policy text.

Each line item produces a calculation trail. Rationale: officers and auditors need to follow the path from billed amount to payable amount, and the trail is the evidence for that.

### M4: Fraud and quality signals

Design response: rule-based checks that produce flags with compared values and page references.
Rationale: the brief asks for signals that an officer can verify. Simple, explainable rules give that directly. A machine-learned fraud score would be harder to justify to an officer or regulator at this stage. The `flag` status separates "review this" from "confirmed."

### M5: Officer workbench

Design response: server-rendered pages with a queue, a claim view, and an action panel. Every value shows its provenance label.
Rationale: server rendering keeps the interface simple to deploy on-premises and reduces the client-side surface that touches claim data. Provenance labels answer the brief's requirement to show what was extracted, inferred, calculated, or entered by a person.

Overrides require a reason and create an audit event. Rationale: an override changes a regulated outcome, so it must be attributable.

### M6: SOAP core integration

Design response: an adapter with a session manager, bounded retries, idempotency keys, and a reconciliation job.
Rationale: the core system is slow (2 to 6 seconds) and its sessions expire, so the adapter has to handle both. Idempotency keys prevent a retry after a timeout from creating a second payment instruction, which is the most costly possible integration error. Reconciliation catches cases where the core system accepted a request but the response was lost.

### M7: Mid-week change request

Design response: policy and rules are versioned data plus code. A new claim type adds a claim-type definition and rule set. A new co-pay rule is a new rule ID with its own tests. Existing rule sets are not modified in place.
Rationale: if the change request is handled as a new version rather than an edit, existing claims are re-runnable against their original policy version, and the changelog shows exactly what changed. The exact requirements will be read from the portal on 23 December and not assumed before release.

## 6. Evaluation harness

The eval hook is exposed only when the environment flag is set. Its routes are `POST /api/eval/claims` and the `status_url` returned from that request, with the status values and result shape from the brief.

The harness is a separate command-line tool that:

1. Submits each gold-set claim through the hook.
2. Polls until `ready` or `failed`.
3. Compares field values (precision, recall, and F1), payable amount (absolute and percentage error), decision accuracy, and flag results against expected values.
4. Records latency per stage and estimated cost per claim (model tokens and OCR compute).
5. Writes a report with the policy version and code commit used.

Runtime code never imports gold data. This separation prevents accidental hard-coding of expected answers, which the brief explicitly warns against.

## 7. Metrics and how they are measured

| Metric | Measured by |
|---|---|
| Median and P90 time from intake to ready | Timestamps on claim and job rows |
| Time from intake to final decision | Timestamp difference from submission event |
| Field F1 on key fields and line items | Eval harness against gold set |
| Payable-amount error | Eval harness against gold set |
| Decision accuracy | Eval harness against gold set |
| Officer acceptance, override, and query rates | Decision and audit tables |
| Queue completion, retry, and failure rates | Job table counts |
| SOAP delivery and reconciliation rate | Submission table |
| Cost per claim and latency per stage | Stage timing and model usage logs |

## 8. Non-functional design

- **Scale.** At 40,000 claims a month, the average is about 1,300 per day. Workers scale horizontally, and the queue absorbs peaks.
- **Reliability.** Each job has a maximum attempt count. Jobs that exceed it move to `failed` with a reason code and appear on an operations view.
- **Security.** Role-based access for officers, reviewers, operations, and administrators. Audit events are write-only from application code.
- **Observability.** Structured logs with correlation IDs. No document content in logs.
- **Deployment.** Docker Compose for on-premises installation, with services for API, workers, Postgres, object storage, and OCR.
- **Testing.** Unit tests for the rules engine and fraud checks. Contract tests for the SOAP adapter against the sandbox. End-to-end tests driven by the eval harness.

## 9. Open items and decisions

| Item | Owner | Needed by |
|---|---|---|
| Vendor selection for model hosting with India processing confirmed in writing | Engineering and Legal | Before first real-document test |
| OCR accuracy on the supplied scans versus Hindi handwriting | Engineering | Day 2 of build |
| Quality score, confidence, and tamper thresholds in `config/quality.yaml` calibrated against the gold set | Engineering | Build day 3 |
| Claimant resubmission process and service-level limit for claims awaiting resubmission | Operations and Legal | Before pilot |
| Change request contents (new claim type and co-pay rule) | Client portal | 23 Dec 2026, 10:00 AM |
| Retention periods for raw documents and derived text | Compliance | Before pilot |
| Final choice of officer interface framework | Engineering | Design review |
