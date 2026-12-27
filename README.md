# Starr ClaimLens — local claims copilot MVP

## React frontend and FastAPI backend

The workbench lives in `frontend/` and the Python API lives in `copilot/`. React calls the API through a same-origin proxy at `/backend`, preserving the session cookie and CSRF protection. The API exposes its OpenAPI documentation at `/docs`.

### Local development

Start the backend from the repository root in one PowerShell terminal.

```powershell
python -m uvicorn copilot.main:app --host 127.0.0.1 --port 8000
```

Start the frontend in a second terminal with Node.js 22 installed.

```powershell
Set-Location frontend
npm.cmd ci
npm.cmd run dev
```

Open http://127.0.0.1:5173. Set `CLAIMLENS_API_URL` before starting Vite if the API uses another address. For local HTTP development, set `SESSION_COOKIE_SECURE=false` in the backend environment if your browser does not accept the secure cookie on localhost. Use HTTPS and secure cookies in deployed environments. Configure the existing admin bootstrap settings before signing in to a new database.

### Docker

```powershell
docker compose up --build
```

Open http://127.0.0.1:3000. The frontend container serves the React build and proxies API requests to the `app` service. Set `FRONTEND_PORT` to change the published frontend port. Configure TLS at the deployment boundary and keep secure cookies enabled outside local HTTP development.

The former server-rendered workbench is available only when `CLAIMLENS_LEGACY_UI=true` is set on the backend. It is intended for compatibility during migration.


This repository contains a local-first, officer-assistance prototype for the supplied synthetic claim pack. It accepts a bundle asynchronously, stores original files on the local filesystem, attempts deterministic local extraction, and returns a traceable recommendation. It is not a claims settlement authority and does not issue payments.

## What works today

- FastAPI service with durable SQLite queue/state, async worker, health/readiness endpoints, and the opt-in `POST /api/eval/claims` / status contract.
- Separate React/Vite officer workbench with queue dashboard, split claim review, OCR/source diagnostics, itemized bills, policy citations, bilingual notices, audit history, SOAP status, uploads, and officer actions. FastAPI remains the API and permission boundary.
- Strict local-file URL allowlist, redirect rejection, DNS checks and pinned IP fetch, 25 MB per-file limit, PDF/JPEG/PNG signature validation, and local file storage.
- `pypdfium2` extracts embedded PDF text and renders pages; local RapidOCR runs before optional `gpt-4.1-mini` vision on weak pages. Claim extraction and policy adjudication remain separate.
- Section/page-preserving policy chunks and hybrid TF-IDF + optional Foundry vector retrieval using `text-embedding-3-small`.
- Ready claims retain an immutable adjudication payload (decision, payable, deductions, reasons, fraud flags, and exact citations) in protected workbench details. Post-adjudication summaries/notices are generated and validated with `gpt-4.1-mini` when configured; otherwise the workbench labels its deterministic template fallback.
- Full claim review includes a persisted OpenTelemetry trace timeline for API intake, document retrieval/OCR, fact extraction, and deterministic adjudication. Trace spans are stored in the local SQLite database and expose operational counts and outcome labels without document contents or source URLs.
- Append-only SQLite audit events, queue/detail/metrics APIs, basic local review UI, and a local **simulated** core adapter with idempotent submissions and reconciliation status.
- Docker Compose and native Python run modes. Runtime code does not import, read, or compare against `gold_set_20.json`.

The app returns `query` when evidence or policy context is insufficient to support a defensible amount. A query may include a numeric provisional payable when the calculation is supported but a separate conflict or review reason requires officer attention. Policy versions are selected by admission date from `policies/registry.yaml`: v1 remains effective through 2026-12-31, and v2 applies from 2027-01-01. The v2 deterministic rules implement day-care classification and network co-pay with citations. Claims missing an admission date do not silently use the newest rules; they query for policy-version review. The supplied claims index does not map policy numbers to Smart/Family/Senior product, and does not provide all member facts, so product and monetary recommendation gaps still require operator/core-system context.

The supplied one-page policy PDFs were inspected locally for the eventual policy-profile work: Smart Health states normal/ICU room limits of 1%/2% of sum insured, a ₹40,000-per-eye cataract sub-limit, and 10% co-pay from age 61; Family Floater states ₹6,000/₹12,000 room limits, ₹35,000 cataract limit, and no co-pay; Senior Care states ₹5,000/₹10,000 room limits, ₹30,000 cataract limit, and 20% co-pay. All three include a 30-day initial wait and 24-month specified-condition wait. These source facts are not yet active runtime rules because the member/product mapping and policy dates/age/sum insured are unavailable.

The loader accepts explicitly mapped `policies/<profile>/vN/rules.yaml` files keyed by exact `policy_number`; it requires a cited `coverage_clause`, quoted Decimal-string money values, and citations for each configured monetary rule. Every citation must exactly match document, page, section, and quote in the sibling `clauses.json`. `room_rent`, `copay`, `exclusions`, `sub_limits`, and `waiting_periods` follow the illustrative schema in `docs/IMPLEMENTATION_GUIDE.md`. Unsupported/missing terms or member context remain unresolved and suppress the payable amount; do not activate a profile until a reviewer has validated the full wording and data mapping.

## Local setup

Python 3.12 is recommended. `pypdfium2` and RapidOCR provide local PDF and OCR processing. For tests, install the declared test dependencies. Foundry calls remain optional for local startup; without configured credentials, flagged pages use RapidOCR and remain unresolved for officer review if local OCR is unavailable.

```powershell
python -m pip install -e ".[test]"
$env:EVAL_HOOK_ENABLED = "true"
$env:EVAL_FILE_BASE_URL = "http://127.0.0.1:8765"
$env:EVAL_FILE_ALLOWED_HOSTS = "127.0.0.1,localhost"
python scripts/serve_eval_files.py --root claims --host 127.0.0.1 --port 8765
```

In another PowerShell window:

```powershell
$env:EVAL_HOOK_ENABLED = "true"
$env:PUBLIC_API_BASE_URL = "http://127.0.0.1:8000"
uvicorn copilot.main:app --host 127.0.0.1 --port 8000
```

For a local container demo, copy `.env.example` to `.env`, set a unique `ADMIN_BOOTSTRAP_PASSWORD` of at least 12 characters for the first run, enable `EVAL_HOOK_ENABLED=true` only while evaluating, then run `docker compose up --build`. The API listens at `http://127.0.0.1:8000`; the file server listens at `http://127.0.0.1:8765` and serves only `claims/<claim_id>/<filename>`. Stop with `docker compose down`. `docker compose down -v` deletes the local SQLite volume; back up any data first. The claim pack file server is loopback-published and the app only accepts its configured origin.

The native app loads both Azure OpenAI and SOAP settings from the ignored local `.env` file. The SOAP sandbox uses `SOAP_MODE=http` and `https://d1zpa9eaxy19y4.cloudfront.net/core`; keep its username and password in `.env` and restart the API after changing settings. Docker excludes local env files, so pass `AZURE_OPENAI_*` and `SOAP_*` through the deployment secret mechanism when running the container.

## Build and export the deployment image

The Dockerfile builds the API runtime image `starr-claims-copilot:local`. It contains the Python service and local OCR binaries/language data, runs as a non-root user, includes a health check, and excludes claim packs, gold answers, tests, reports, and local secrets from its build context. SQLite and uploaded documents are stored under `/data`; mount persistent storage there. The image defaults to `SOAP_MODE=mock`; Foundry calls remain disabled until their endpoint, key, and approved deployment names are explicitly configured.

With Docker Desktop/Engine running, build and smoke-test the image:

```powershell
docker build --pull -t starr-claims-copilot:local .
docker run --rm -p 127.0.0.1:8000:8000 -v starr-claims-data:/data `
  -e DATA_REGION=IN `
  -e ADMIN_USERNAME=admin `
  -e ADMIN_BOOTSTRAP_PASSWORD="<set-a-unique-secret>" `
  -e SESSION_COOKIE_SECURE=true `
  starr-claims-copilot:local
```

In another terminal, confirm readiness with `curl http://127.0.0.1:8000/healthz` (or `Invoke-WebRequest` in PowerShell). Stop the container with Ctrl+C. For an offline/on-prem transfer, export the built image with `docker save -o starr-claims-copilot.tar starr-claims-copilot:local`; transfer the archive through the approved channel, then run `docker load -i starr-claims-copilot.tar` on the deployment host. Rebuild and re-export after source or dependency changes; the `.tar` is a generated deployment artifact and should not be committed.

For managed deployment, use a unique image tag/release ID instead of `local`, mount a protected persistent volume at `/data`, inject the first-admin password and SOAP credentials via the deployment secret mechanism, and place the service behind an HTTPS reverse proxy. Keep the host port loopback-bound unless a reviewed TLS/network policy explicitly requires otherwise. Confirm the sandbox's data handling and operation contract before using it with real claims. Docker image packaging does not make the current MVP production-ready; the limitations below still apply.

## Evaluation hook

Enable `EVAL_HOOK_ENABLED=true` only for an authorized local evaluation. Submit:

```json
{
  "claim_id": "LOCAL-001",
  "policy_number": "operator-supplied",
  "files": ["http://127.0.0.1:8765/CLM001/scan_01.pdf"],
  "network": true
}
```

Poll the absolute `status_url` returned by the API (local route: `GET /api/eval/claims/{claim_id}/status`). `ready` includes exactly `decision`, `payable_amount`, `fields`, `fraud_flags`, and `claim_type`; non-ready results do not leak partial extraction. A query is a completed recommendation and may include a numeric provisional payable. The eval flag array is restricted to the four contract values; internal `tamper_or_quality`/quality diagnostics remain workbench-only. For Compose, external requests use `127.0.0.1:8765`; the worker maps that explicitly allowlisted origin to the private Compose `file-server` service.

## M7 policy rollout and evaluation

M7 rules are selected by admission date, so already queued claims retain the rule version for their admission date when their worker evaluates them. Claims with a known admission date before 2027-01-01 resolve to v1; claims from 2027-01-01 resolve to v2. A missing or invalid admission date is sent to officer query instead of guessing a version. Day-care is detected from “day care”/“day-care” in the discharge summary or same-day admission and discharge. Its type appears in the workbench and decision reasons. V2 skips room-rent proportionate deduction for day-care claims, while keeping the other configured deductions. The non-network 15% co-pay is applied after other deductions and age co-pay, with a 30% total cap. If network status is unknown, the officer can set it in the workbench and re-run adjudication.

Five synthetic M7 regression cases were evaluated against v1 and the date-selected rules. All five matched their expected v2 result (5/5); this isolates the rule changes from the golden pack’s incomplete member/product mappings.

| Case | Date-selected rules | Payable before | Payable after |
| --- | --- | ---: | ---: |
| Day-care skips room proportion | Smart v1 → v2 | ₹4,000 | ₹20,000 |
| Senior non-network, combined cap | Senior v1 → v2 | ₹40,000 | ₹35,000 |
| Day-care plus Smart non-network | Smart v1 → v2 | ₹45,000 | ₹37,500 |
| Cutoff: 2026-12-31 | Senior v1 → v1 | ₹40,000 | ₹40,000 |
| Cutoff: 2027-01-01 | Senior v1 → v2 | ₹40,000 | ₹35,000 |

The 20-claim golden eval was rerun with LLM calls disabled and local OCR. Historical baseline `verify2-20261224` and this run both reached 20 ready, 0 failed, and 0 request errors. Decision matches were 2/20 (10%) in this run; payable amounts were available for 11/20, with 7/11 within 2% (median percentage error 0.04%). Missing or mismatched product/member context still limits golden accuracy; these measurements are not a production accuracy claim. Reports are in `eval/reports/report-verify2-20261224.json` and `eval/reports/report-m7isolated-20261226.json`; M7 case details are in `eval/reports/m7-cases.json`.

The evaluation-only converter `eval.gold_pack.load_root_gold_pack()` reads the actual root `gold_set_20.json` (a top-level list) and `claims_index.json` (a top-level list of claim records). It joins by `claim_id`, resolves files under `claims/<claim_id>/`, preserves every provided payable as `Decimal` including numeric payables on query claims CLM008 and CLM016, and does not invent gold fraud flags (the source gold file has no `fraud_flags` field). Application runtime under `copilot/` never imports or reads this evaluation data.

### Safety and SOAP evaluation (2026-12-27)

The initial complete baseline (`report-baseline-localprofile-f1e12b3.json`) processed 20/20 claims with 0 failures and 0 request errors. Decision accuracy was 2/20 (10%). Payables were scored for 11/20; 7/11 were within 2% and 4/11 matched exactly. After extraction, rules, policy-version, settlement, and SOAP changes, the final deterministic run (`report-final2soapf1e12b3.json`, `SOAP_MODE=http`, LLM disabled) processed 20/20 with 0 failures and 0 request errors. Decision accuracy was 14/20 (70%); payables were scored for 20/20, all within 2%, and 14/20 matched exactly. The six remaining decision differences are the existing gold `approve` versus engine `partial` cases below. The configured approve/partial thresholds were left unchanged; excluding those six small-deduction cases, the other 14 decisions match (14/14).

| Claim | Gold decision | Engine decision | Gold payable / billed | Engine reason codes |
| --- | --- | --- | ---: | --- |
| CLM001 | approve | partial | ₹51,300 / ₹51,950 | `CLAIM_TYPE_INPATIENT` |
| CLM004 | approve | partial | ₹35,700 / ₹35,950 | `MISSING_DOCUMENT:investigation_report`, `CLAIM_TYPE_INPATIENT`, `LATE_SUBMISSION_REVIEW` |
| CLM006 | approve | partial | ₹84,400 / ₹85,600 | `MISSING_DOCUMENT:investigation_report`, `CLAIM_TYPE_INPATIENT`, `LATE_SUBMISSION_REVIEW` |
| CLM007 | approve | partial | ₹83,900 / ₹84,900 | `DUPLICATE_BILL`, `MISSING_DOCUMENT:investigation_report`, `CLAIM_TYPE_INPATIENT`, `LATE_SUBMISSION_REVIEW` |
| CLM011 | approve | partial | ₹114,500 / ₹114,750 | `CLAIM_TYPE_INPATIENT`, `LATE_SUBMISSION_REVIEW` |
| CLM017 | approve | partial | ₹131,400 / ₹133,450 | `MISSING_DOCUMENT:investigation_report`, `CLAIM_TYPE_INPATIENT`, `LATE_SUBMISSION_REVIEW` |

These are also the gold `approve` claims whose payable is below the billed total. The reasons identify the applied claim type and, where present, documentation or late-submission review context. No threshold change was made to force a gold-label match.

The configured SOAP sandbox was verified read-only: all 58 distinct policy numbers in `claims_index.json` returned `found` and a normalized start date (0 without a start date). The 20-claim final run used real `GetPolicy` reads and made no `SubmitClaimDecision` calls. Its reported SOAP policy status can be absent because the sandbox `GetPolicy` contract does not return a status field; only explicit inactive status is treated as inactive. No official M7 policy wording PDF was supplied, so the version directories retain version-local copies of the supplied wording and cite the M7 change request separately. M7’s independent regression evaluation remains 5/5, including the 2027-01-01 cutoff.

## Run the offline eval harness

The harness submits only `POST /api/eval/claims` and polls the exact returned `status_url`; it never opens documents or reads application tables. It sends `files` as local URLs rooted at the `claims` directory, matching the file-server path layout above. Generated API claim IDs use a run-ID prefix so repeated evaluations do not collide with previous local submissions. Native mode requires the API and local pack file server above to be running with the same base URLs. From the repository root:

The supplied claim scans, gold answers, and policy wording PDFs are evaluation inputs, not application source, and are intentionally excluded from Git. To run the offline evaluation, place the authorized pack locally in the project root so `claims/`, `claims_index.json`, and `gold_set_20.json` are present; place approved policy PDFs under `policies/` for the experimental OCR handoff. Do not add claimant documents, policy source documents, or gold outcomes to a public repository.

For a one-command Windows run, the helper starts a temporary local API and claims file server, enables the evaluation hook, waits for both services, runs all 20 gold claims, saves a unique report, and stops only the processes it started:

```powershell
Set-Location C:\Users\ASUS\Desktop\Accio_jobs
python -m pip install -e ".[test]"
.\scripts\run_local_eval.ps1 -ApiPort 8002
```

Ports 8002 and 8765 must be available. The helper uses a local evaluation database under `%LOCALAPPDATA%\StarrHealthClaimsCopilot\local-eval`; reports are saved under `eval\reports`. Each run receives a unique ID automatically. Choose a different `-ApiPort` or `-FilesPort` if needed. If running the API yourself instead, `PUBLIC_API_BASE_URL` must exactly match the `--api-base-url` passed to the eval runner, including its port. A mismatch causes returned `status_url` values to fail local validation and claims to be counted unavailable.

```powershell
python -m eval.run_eval `
  --root . `
  --api-base-url http://127.0.0.1:8000 `
  --files-base-url http://127.0.0.1:8765 `
  --out eval/reports/local-eval.json `
  --run-id local-20261224
```

For Compose, run the same command on the host after `docker compose up --build` with the `.env` opt-in enabled; both API and file server are published on loopback. `--run-id` must be unique for each invocation (or use a new timestamped ID); API claims are retained and are not overwritten. Default polling is every 2 seconds, with a 600-second per-claim timeout. The runner rejects public API/file-server hosts and status URLs that change origin or claim route.

The JSON report includes field precision/recall/F1, exact decision accuracy/confusion (missing/failed decisions count as incorrect), per-claim payable absolute/percentage error and median/P90/share within 2%, and latency median/P90 from intake to `ready`. Fraud precision/recall is calculated only if gold rows provide `fraud_flags`; the current 20-row gold set does not, so the report marks those metrics unavailable rather than assuming no flags. Model/OCR cost rates are configurable with `--model-cost-per-1k-tokens` and `--ocr-cost-per-second`; the current eval status contract exposes neither token counts nor local OCR CPU durations, so unmeasured per-claim costs are reported `null`, not as zero. With no Foundry credentials configured, deterministic local runs make no model calls.

## API/workbench authentication

The workbench uses local Argon2id-backed user accounts. On an empty database only, set `ADMIN_BOOTSTRAP_PASSWORD` to a unique password of at least 12 characters (and optionally `ADMIN_USERNAME`) before the first app start. No account or password is seeded by default; remove the bootstrap value after that initial start. An admin can create users through the API. Passwords are stored only as Argon2 hashes.

1. `POST /auth/login` with JSON `{"username":"...","password":"..."}`. The response includes a CSRF token; the session itself is opaque, server-side, and stored only as a SHA-256 token hash in SQLite. The browser cookie is HttpOnly, Secure, SameSite=Strict.
2. Keep the returned `csrf_token` in the same-origin client and send it as `X-CSRF-Token` for state-changing session-cookie requests.
3. Admins create users with `POST /auth/users` and the CSRF header, body `{"username":"officer1","password":"unique 12+ characters","role":"officer"}`. Roles are `officer`, `senior_officer`, `operations`, and `admin`.
4. `POST /auth/logout` requires the current session cookie and CSRF header.

Sessions expire after 30 minutes idle or 8 hours absolute; a new login invalidates that user's existing session. Login failures are rate-limited (five failures in 15 minutes). All workbench reads require an authenticated role. Officer, senior officer, and admin roles may perform actions; only senior officers and admins may override. `X-Actor` and `X-Role` headers are ignored. In local HTTP testing, Secure-cookie behavior may require HTTPS or a client that accepts secure cookies; do not disable Secure in shared deployments.

## API/workbench

- `GET /healthz`, `GET /ops/readiness`
- `GET /workbench/queue`, `GET /workbench/claims/{id}`, `GET /workbench/metrics`
- `GET /workbench/claims/{id}/trace` returns the authenticated claim's ordered OpenTelemetry spans.
- `POST /workbench/claims/{id}/actions` with `approve`, `reject`, `query`, `override`, `request_resubmission`, `accept_field`, or `correct_field`.
- `GET /workbench/claims/{id}/reconciliation`

The HTML queue/detail pages are a local shell over these authenticated APIs. Do not expose it on a network or use real claims until encrypted data stores, retention, authorization review, and audit administration are reviewed. `SOAP_MODE=mock` uses the local simulated source; `SOAP_MODE=http` uses the configured SOAP sandbox and session-based SOAP client.

## Data, privacy, and known limitations

- With no Foundry credentials configured, application files, derived values, SQLite state, and audit data stay in the local `DATA_DIR`/Compose volume. When configured, only flagged page images, bounded grounded chat context, and post-adjudication language payloads are sent to the approved Foundry endpoint; clean digital pages and all adjudication remain local.
- `.env.example` has only safe local settings; `.env` is ignored. Never reuse sample values outside an isolated machine.
- No request/document contents or SOAP credentials are logged. The evaluation file server suppresses access-path logs.
- `pypdfium2` is required for PDF text/rendering. Without configured Foundry credentials, flagged pages use local RapidOCR when available; otherwise they remain unresolved for officer review. Handwriting/Hindi extraction quality, confidence calibration, image quality metrics, near-duplicate/tamper detection, and source-image overlays still require evaluation.
- The policy product/member mapping is unresolved and no monetary policy profile is activated. Do not treat generated payable amounts as production recommendations.
- The mock core does not make a SOAP request, model real latency/session expiry/retries, or evidence delivery to the real core. Production WSDL, operation mapping, session handling, credentials and reconciliation are deployment work.
- Officer-to-claim assignment enforcement and password recovery/MFA are not implemented. Pilot data must be synthetic or approved and kept in the local/private India-resident environment.

## Five-officer shadow pilot and measurement plan

Begin with five claims officers, approved/synthetic India-resident data, and shadow recommendations; no automatic payment. Baseline is the current four-day turnaround from the brief. Measure intake-to-recommendation and intake-to-final-decision median/P90 from claim/audit timestamps; field F1, decision match and payable error (including share within 2%) against the offline gold set; officer acceptance/override/query/rework from action events; duplicate/quality false-positive rate from officer dispositions; queue retries/failures from job attempts; SOAP accepted/reconciled rates from submission records; and local compute/model cost (zero hosted-model cost in this disabled-LLM profile) plus stage latency.

Use the 20-claim gold data only through the separate eval harness above; do not present synthetic measurements as production outcomes. Provisional gates for an expanded pilot: at least 95% decision match, at least 95% payable amounts within 2%, at least 98% extraction F1 on required fields, under 5% officer-confirmed false-positive review flags, under 1% terminal queue failures, and 100% submission reconciliation. Revise if one gate misses; stop automated recommendation use for any unresolved high-impact policy/privacy error. A reviewer must sign off on accuracy, privacy, workload, and core reconciliation before expansion.

## Risks and mitigations

| Risk | Current mitigation / required next step |
|---|---|
| Incorrect OCR or field extraction | Evidence/provenance and query-first handling; calibrate OCR/confidence and add visual source overlays before pilot. |
| Ambiguous policy or missing member facts | Policy mapping is unresolved, so no policy monetary result is presented; obtain authoritative plan mapping and member data. |
| False fraud signals | Flags are review prompts, never accusations; tune from officer dispositions and measure false-positive rate. |
| Duplicate core submission | Mock uses deterministic idempotency key and persisted uniqueness; production SOAP timeout/session/retry contract remains unimplemented. |
| Local service outage | SQLite persists queue state and interrupted jobs are re-queued; bounded retries; monitor health/readiness. |
| Credential leakage / data leaving India | No hosted calls or real credentials; local-only defaults; use reviewed secrets, network controls, India-resident storage/model/log/backup/support boundary before deployment. |
| Unauthorized access | Argon2id credentials, server-side sessions, role checks and CSRF guard; assignment enforcement and deployment security review remain required. |

## Tests

```powershell
python -m pytest -q
python -m pytest -q --cov=copilot --cov=eval --cov-report=term-missing
```

Tests cover deterministic policy arithmetic, citations, unresolved-policy safety, URL allowlisting, SOAP mock idempotency, SQLite audit append-only behavior, extraction/classification helpers, worker filename/date/duplicate helpers, grounded chat/history and notice validation, workbench auth/actions/path safety, eval/runtime separation, conversion of the actual root gold/index schemas (including invalid-pack errors), metric scoring, and eval API/status response contracts. Dependencies, including `pypdfium2` and RapidOCR, are declared in `pyproject.toml`.

See [CHANGELOG.md](CHANGELOG.md). The implementation intentionally leaves the unprovided 23 Dec change request unimplemented rather than guessing its claim type or co-pay rule.

## Multi-Agent Claim Workflow (English & Hindi)

The repository includes a local-first OCR layer, an LLM settlement handoff layer, and a 4-agent workflow (`copilot/agents/`) inspired by `alisoliman/insurance-multi-agent` for English and Hindi health claims:

- **OCR Layer (`copilot/ocr.py`)**: Uses `pypdfium2` for embedded PDF text and rendering, runs RapidOCR before optional vision, and preserves page/line/bounding-box provenance where available. The `Tier2Extractor` interface routes only weak pages to Foundry vision when configured. Extractor methods and confidence are recorded when available; model output feeds extraction, never adjudication.
- **LLM Handoff (`copilot/llm_handoff.py`)**: Sends only the completed deterministic decision, payable, deductions, fraud flags, and cited clauses for English/Hindi notice drafting and clause explanation. A validator rejects changed decisions, payable amounts, reason codes, or unsupported numeric claims.
- **Multi-Agent Orchestrator (`copilot/agents/`)**:
  1. `ClaimAssessorAgent` — aggregates OCR text, detects `en` / `hi` (Devanagari) scripts, and extracts structured claim facts.
  2. `PolicyCheckerAgent` — can retrieve section/page-bound policy chunks via hybrid TF-IDF + `text-embedding-3-small` `PolicyRetriever` (`copilot/agents/policy_rag.py`) and runs deterministic adjudication.
  3. `RiskAnalystAgent` — flags `total_mismatch`, `name_age_mismatch`, `impossible_dates`, `ocr_no_text`, and `low_ocr_confidence`.
  4. `CommunicationAgent` — drafts bilingual (`en` + `hi`) settlement / query notices.

### Running the Multi-Agent & Batch Scripts

```bash
# Run the 4-agent workflow across all claims (outputs JSON report)
.venv/bin/python scripts/run_multi_agent.py --output data/multi_agent_results.json

# Run on a single claim with Hindi primary notice
.venv/bin/python scripts/run_multi_agent.py --claim CLM001 --language hi

# Run OCR + fact extraction + LLM handoff batch script
.venv/bin/python scripts/run_ocr_llm_batch.py --output data/ocr_llm_results.json
```

### Access & API Keys Needed

- **Current local-first setup (no API keys required):**
  - Runs fully offline with Foundry unset. Configure `.env` to enable only the approved Azure deployments.
  - Without Foundry credentials, clean digital PDFs use PDFium embedded-text extraction and flagged pages attempt local RapidOCR; pages with no available extraction result require officer review.
- **Approved Microsoft Foundry integration:**
  - Set `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4.1-mini`, and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small`.
  - No OpenAI public endpoint, Ollama, `gpt-4.1-nano`, `grok-4.3`, external search, or separate Document Intelligence resource is part of claim processing.
  - **GitHub push access**: Personal access token / SSH key (or authenticated Git credential manager) for `https://github.com/RK-YADAV/Starr_ClaimLens`.
