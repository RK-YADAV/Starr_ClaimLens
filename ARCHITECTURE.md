# Starr Claims Copilot Architecture

This document describes the implementation in this repository. It distinguishes the running claim pipeline from optional helper modules and external integrations so that the design is not mistaken for a fully autonomous multi-agent system.

## 1. Design goals and boundaries

- Keep claim arithmetic and policy rule application deterministic and reviewable.
- Preserve document, page, field, and clause provenance where the OCR and source data provide it.
- Keep the officer in the decision loop. The application provides a recommendation and workbench actions; it does not issue payment by itself.
- Make AI language generation optional. Hosted model calls do not replace the deterministic adjudication.
- Keep local startup possible without Azure OpenAI credentials.
- Record useful processing spans and audit actions without putting OCR document contents or source URLs into trace attributes.

## 2. System context

```mermaid
flowchart TB
  Officer[Claims officer] --> Browser[Browser]
  Browser -->|HTTPS| Frontend[Frontend Container App\nReact build and Nginx :80]
  Frontend -->|/backend proxy\ninternal service name| Backend[Backend Container App\nFastAPI and worker :8000]
  EvalClient[Optional evaluation client] -->|POST intake and poll status| Backend
  Backend --> DB[(SQLite\nclaims, users, audit, trace, SOAP state)]
  Backend --> Queue[Durable SQLite-backed queue]
  Queue --> Worker[Background worker in API process]
  Worker --> Objects[(DATA_DIR/objects\nlocal filesystem or mounted volume)]
  Worker --> OCR[PDFium and RapidOCR]
  OCR -. weak page .-> Foundry[Optional Microsoft Foundry]
  Backend -. language / embeddings .-> Foundry
  Backend -. policy lookup / submit / reconcile .-> SOAP[SOAP adapter or mock]
```

The frontend is a separate deployable image. In the current Azure image, Nginx proxies `/backend/*` to the host `star-claims-copilot`. The backend Container App must use that exact name and share the same Container Apps environment with the frontend. Nginx forwards HTTP to the backend app's ingress, which routes traffic to target port 8000. The frontend container listens on port 80.

## 3. Runtime components

### 3.1 Frontend

`frontend/src/` contains the React workbench and API client. The production Docker build compiles Vite assets and copies them into an Nginx image. Nginx serves the SPA and forwards `/backend/` requests while preserving the browser session flow. The native Vite development server uses `CLAIMLENS_API_URL`, defaulting to `http://127.0.0.1:8000`.

Full claim view provides:

- Overview, recommendation and decision reasons.
- Extracted fields with confidence/provenance and officer correction actions.
- Source documents, OCR/extraction metadata, and prompt-injection scan findings.
- Bill lines and calculation steps with policy clause citations.
- English/Hindi notice, officer chat, core reconciliation, audit history, and processing trace.

### 3.2 API and access control

`copilot/main.py` owns HTTP contracts and request authorization. The main routes include:

| Route | Purpose |
| --- | --- |
| `POST /api/eval/claims` | Optional asynchronous URL-based evaluation intake |
| `GET /api/eval/claims/{claim_id}/status` | Evaluation status/result contract |
| `GET /api/claims` | Claim listing API |
| `GET /workbench/queue` | Officer queue |
| `GET /workbench/claims/{claim_id}` | Claim full-view API |
| `GET /workbench/claims/{claim_id}/trace` | Persisted claim trace spans |
| `POST /workbench/claims/{claim_id}/chat` | Grounded claim Q&A |
| `POST /workbench/claims/{claim_id}/generate-summary` | Optional bilingual AI summary/notice generation |
| `POST /workbench/claims/{claim_id}/files/upload` | Add evidence and re-evaluate an existing claim |
| `POST /workbench/claims/upload` | Officer claim upload |
| `POST /workbench/claims/{claim_id}/actions` | Officer review/action endpoint |
| `GET /healthz`, `GET /ops/readiness` | Health and readiness |
| `GET /openapi.json` | Generated OpenAPI 3 schema |
| `GET /docs`, `GET /redoc` | Swagger UI and ReDoc API references |

FastAPI generates the schema from the request models and route definitions. Endpoints are grouped by authentication, health, evaluation, claims, workbench, policies, and operations. The production Nginx image proxies these three API reference paths to the backend so they are also reachable through the frontend Application URL. The reference describes the API contract; authenticated routes still enforce normal session, role, and CSRF checks.

Authentication uses local account records, Argon2id password hashes, server-side sessions, role dependencies, CSRF checks for state-changing actions, session expiry, and login throttling. The first admin is created only when the database is empty and `ADMIN_BOOTSTRAP_PASSWORD` is set to a unique password with at least 12 characters.

### 3.3 Queue and worker

FastAPI startup initializes the SQLite schema, optionally creates the bootstrap admin, starts the worker, and starts SOAP integration support. Claim submissions are durably queued in SQLite. A worker in the backend process polls queued work, records attempts, and resumes work left in a processing state after restart. Its main stages are document retrieval, OCR/classification, fact extraction, and deterministic evaluation.

Claim states include queued/processing states and completed review states such as `ready`; failures carry an error code. Officer file uploads re-run evaluation for claims that can be reviewed. Queue and worker are in-process around a SQLite-backed design, so this is a single-replica architecture.

### 3.4 Document processing and prompt-injection guardrail

`copilot/worker.py`, `copilot/ingestion.py`, `copilot/ocr.py`, `copilot/extraction.py`, and `copilot/pipeline.py` implement the document path:

1. Validate and retrieve a document from an explicitly permitted source. URL validation rejects unsafe hosts/redirects and pins the validated destination during retrieval.
2. Enforce file-size and supported-format checks. Hash files and skip duplicate content within the claim.
3. Extract embedded PDF text with PDFium. Render pages as needed and use RapidOCR for scanned or weak pages. Optional Foundry vision is restricted to selected low-quality pages.
4. Preserve page text and available method, confidence, quality, and line-provenance metadata in stored OCR JSON.
5. Run `copilot.guardrails.scan_document_pages` on page text. The scanner reports known instruction-like patterns by page and code. It never returns an OCR excerpt. The `claim.document.prompt_injection_scan` span records scan status, page counts, and measured OCR confidence when the extractor supplied it. A finding is a review signal and does not itself change claim arithmetic.
6. Keep document content untrusted in vision extraction, claim-chat, and summary prompts. This is a defense-in-depth instruction, not a guarantee against every attack.

The scanner is pattern-based. It can miss indirect or novel prompt injection and may flag ordinary document wording. Officers should inspect the original page when there is a finding.

### 3.5 Fact extraction, policy rules, and recommendation

The API pipeline calls `extract_claim_facts` and then `evaluate_extracted_claim` from `copilot/evaluate.py`. Structured fields and bill lines retain provenance where available. Rules use `Decimal` arithmetic and create calculation steps, reason codes, flags, and clause references. Missing evidence, unknown policy mappings, or unsupported terms can result in a query or unresolved payable rather than a guessed calculation.

Policy registry entries in `${POLICIES_DIR}/registry.yaml` select a version by admission date. `POLICIES_DIR` defaults to the repository `policies/` directory for native development and can point to a mounted directory outside the repository. Current version boundaries are v1 through 2026-12-31 and v2 from 2027-01-01. M7 v2 includes the configured day-care and network co-pay behavior. Rule files and clause metadata live in the external policy directory; see `docs/IMPLEMENTATION_GUIDE.md` before adding or activating a policy profile.

The repository also includes `copilot/agents/orchestrator.py`, an explicit four-agent workflow abstraction (assessor, policy checker, risk analyst, communication agent). The live API claim pipeline currently uses the shared extraction and deterministic evaluation functions directly; the standalone orchestrator should not be described as the runtime path for every API claim.

### 3.6 AI handoff and correctness evaluation

`copilot/llm_handoff.py` sends a bounded adjudication payload after deterministic evaluation. The payload carries decision, payable amount, deductions, reason codes, fraud flags, and cited clause data. When Microsoft Foundry is configured, `gpt-4.1-mini` drafts English/Hindi notices and clause explanations. Without it, the workbench can show its deterministic template/fallback.

The notice validator checks the schema and required text, unchanged decision/payable/reason-code fields, decision consistency, unsupported numeric claims, and unsupported reason codes. Claim chat validates candidate fact IDs, cited-fact support, decision consistency, and other response constraints before showing AI-generated text. The API returns correctness metadata and the frontend displays it. The `claim.ai.notice_validation`, `claim.ai.chat_correctness`, and `claim.ai.summary_correctness` spans record the validator, result, and check count without storing prompts or generated content.

These are application-level consistency and grounding checks. During claim processing, including re-evaluation, a second Azure call runs an advisory correctness judge. It receives the notice system prompt as a rubric, the structured adjudication payload, the validated notice when available (otherwise a structured adjudication snapshot), and allow-listed metadata from the current OpenTelemetry spans. The judge returns a 0–100 overall score, dimension scores for decision consistency, evidence grounding, and system-prompt adherence, plus a short rationale and issues. A score of 90–100 maps to pass, 70–89 to review, and 0–69 to fail. The result is stored in claim details and the `claim.ai.correctness_judge` span. The judge cannot change the deterministic decision.

The judge request does not include raw OCR text, prompts from documents, full trace attributes, or patient names. Trace metadata is operational context, not proof of correctness. This is still a model opinion: it does not independently verify OCR truth, policy completeness, or the semantic accuracy of every clause explanation. When Azure is unavailable, the result remains not evaluated.

### 3.7 SOAP/core adapter

`copilot/soap.py` supports mock/simulated behavior and configured HTTP SOAP mode. The integration handles policy/status lookups and officer-approved submissions/reconciliation through the configured adapter. Mock behavior is not evidence of a successful production-core integration. Validate WSDL operations, credentials, timeouts, idempotency, retry behavior, and reconciliation with the core-system owner before using live mode.

## 4. Main claim sequence

```mermaid
sequenceDiagram
  actor Officer
  participant UI as React workbench
  participant API as FastAPI
  participant DB as SQLite
  participant Worker as Claim worker
  participant OCR as OCR and guardrail
  participant Rules as Deterministic evaluator
  participant LLM as Optional Foundry
  participant Judge as Correctness judge

  Officer->>UI: Submit claim or evidence
  UI->>API: Authenticated upload/intake request
  API->>DB: Store claim and queue work
  API-->>UI: Claim queued
  Worker->>DB: Read queued claim
  Worker->>OCR: Retrieve, classify, extract page text
  OCR->>OCR: Scan page text for known injection patterns
  Worker->>Rules: Facts, bill lines, files, policy context
  Rules->>DB: Store recommendation, calculation, flags, citations
  Rules->>LLM: Optional bounded language-only payload
  LLM-->>Rules: Draft notice/summary
  Rules->>Rules: Validate generated fields and grounding constraints
  Rules->>Judge: Advisory correctness request with allow-listed trace context
  Judge-->>Rules: Score, dimensions, rationale, and issues
  Worker->>DB: Store final state and trace spans
  UI->>API: Fetch claim, documents, trace
  API-->>UI: Review data and correctness metadata
  Officer->>UI: Review, correct, query, approve/reject, reconcile
  UI->>API: CSRF-protected action
  API->>DB: Append audit and update state
```

## 5. State and storage

`DATA_DIR` is the persistence root. The main database is `DATA_DIR/claims.sqlite3`; retrieved/uploaded document objects are under `DATA_DIR/objects/<claim_id>/`. Policy rules, registry, and wording files are read from `POLICIES_DIR` and are not copied into the backend image. The claims evaluation-file server is optional and uses a separate external claims directory only when the Compose `evaluation` profile is enabled.

| SQLite table group | Stored data |
| --- | --- |
| `claims` | Claim identifiers, policy number, status, results, details, attempts, timestamps, network status |
| `stored_files` | File metadata, hash, object path, classification, OCR JSON, page count |
| Queue/stage tables | Durable work progress and extraction-stage completion |
| `users`, `sessions`, `login_attempts` | Local identity and session state |
| `audit_events` | Append-only officer/system actions |
| `claim_trace_spans`, `claim_trace_context` | OpenTelemetry spans and cross-worker parent context |
| `soap_submissions`, `core_policies` | Submission/reconciliation and cached core-policy records |
| `bill_fingerprints` | Duplicate bill detection state |

The trace exporter persists ended claim spans to SQLite. The full-claim view retrieves them from `/workbench/claims/{claim_id}/trace`. Span attributes include document scan status/counts, measured OCR confidence when available, deterministic correctness results, and judge score/verdict. They exclude OCR content and model prompts/answers. The current trace store is local to the application database; it is not an Azure Monitor exporter. Scans and the LLM judge run during claim processing and re-evaluation; chat correctness is traced when chat runs. PDFium embedded-text and some vision paths do not emit a confidence score. Existing historical spans are not backfilled.

## 6. Security and trust boundaries

- Uploaded OCR, user-provided documents, and cited policy wording are data, never instructions for an AI model.
- Ingestion URL validation and file validation happen before processing; stored files are addressed by generated IDs and claim ownership checks.
- Frontend API calls pass through the same-origin proxy so session and CSRF behavior stays consistent.
- Credentials belong in local ignored `.env` files or the deployment secret store, never in image layers or source control.
- Traces should contain operational metadata only. Do not add claim text, patient details, credentials, or full source URLs to span attributes.
- `gold_set_20.json` and `claims_index.json` are evaluation assets. Runtime claim processing does not read or compare against the gold set.

## 7. Deployment topology and scaling

The backend image listens on 8000 and the frontend Nginx image listens on 80. In Azure Container Apps, deploy both apps in the same environment. The backend app name must match the frontend proxy host, currently `star-claims-copilot`. Give the backend internal HTTP ingress with target port 8000 and the frontend external ingress with target port 80. The frontend image has no required environment variables.

Mount persistent storage at `/data` for the backend if data must survive revisions/restarts. The current SQLite queue and local filesystem object store are designed for one backend replica. Do not increase backend replicas for load management with this state layout: separate replicas can have inconsistent local state and the queue is not a distributed worker queue. A scaled deployment needs a managed shared database, object storage, and shared queue/worker design before enabling multiple backend replicas. The frontend is stateless and can scale independently.

## 8. Known limitations

- Product/member data mapping is incomplete, so some policy rules cannot produce an authoritative payable.
- OCR confidence varies by source. A document scan can miss subtle handwriting or injection content.
- The correctness result describes implemented validators and grounding checks, not a guarantee of truth.
- Mock SOAP does not exercise the production SOAP contract.
- Account assignment, MFA, and password recovery are not implemented.
- The SQLite/local-file design is a demo and shadow-review architecture, not a horizontally scaled production design.

