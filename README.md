# Starr ClaimLens — local claims copilot MVP

This repository contains a local-first, officer-assistance prototype for the supplied synthetic claim pack. It accepts a bundle asynchronously, stores original files on the local filesystem, attempts deterministic local extraction, and returns a traceable recommendation. It is not a claims settlement authority and does not issue payments.

## What works today

- FastAPI service with durable SQLite queue/state, async worker, health/readiness endpoints, and the opt-in `POST /api/eval/claims` / status contract.
- Strict local-file URL allowlist, redirect rejection, DNS checks and pinned IP fetch, 25 MB per-file limit, PDF/JPEG/PNG signature validation, and local file storage.
- Optional local PyMuPDF/Tesseract extraction, deterministic regex field/line extraction, field provenance/evidence links, internal review flags, and `Decimal` arithmetic in the policy rules engine.
- Append-only SQLite audit events, queue/detail/metrics APIs, basic local review UI, and a local **simulated** core adapter with idempotent submissions and reconciliation status.
- Docker Compose and native Python run modes. Runtime code does not import, read, or compare against `gold_set_20.json`.

The app returns `query` with a null payable only when evidence or policy context is insufficient to support a defensible amount. A query may include a numeric provisional payable when the calculation is supported but a separate conflict or review reason requires officer attention; the API preserves that amount. The supplied `claims_index.json` is at the repository root, is a top-level list of 60 entries with `claim_id`, `policy_number`, and relative `files`, covering `CLM001` through `CLM060`. It contains no mapping from those policy numbers to Smart/Family/Senior product, and the required member age, sum insured, and policy start date are not part of the intake contract. Smart limits and some waiting/co-pay rules need those member facts. Runtime therefore does not infer a product from the number or use gold outcomes as a lookup. The deterministic engine supports cited, operator-supplied fixed room-rent limits, proportionate deductions, exclusions, sublimits, and co-pay. Complete reviewed policy profiles/member lookups before enabling monetary recommendations.

The supplied one-page policy PDFs were inspected locally for the eventual policy-profile work: Smart Health states normal/ICU room limits of 1%/2% of sum insured, a ₹40,000-per-eye cataract sub-limit, and 10% co-pay from age 61; Family Floater states ₹6,000/₹12,000 room limits, ₹35,000 cataract limit, and no co-pay; Senior Care states ₹5,000/₹10,000 room limits, ₹30,000 cataract limit, and 20% co-pay. All three include a 30-day initial wait and 24-month specified-condition wait. These source facts are not yet active runtime rules because the member/product mapping and policy dates/age/sum insured are unavailable.

The loader accepts explicitly mapped `policies/<profile>/vN/rules.yaml` files keyed by exact `policy_number`; it requires a cited `coverage_clause`, quoted Decimal-string money values, and citations for each configured monetary rule. Every citation must exactly match document, page, section, and quote in the sibling `clauses.json`. `room_rent`, `copay`, `exclusions`, `sub_limits`, and `waiting_periods` follow the illustrative schema in `docs/IMPLEMENTATION_GUIDE.md`. Unsupported/missing terms or member context remain unresolved and suppress the payable amount; do not activate a profile until a reviewer has validated the full wording and data mapping.

## Local setup

Python 3.12 is recommended. For the API and evaluation harness, install the declared test/eval dependencies. OCR dependencies are optional; add `[ocr]` and a local Tesseract executable with language data (`eng`, optionally `hin`) only when available.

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

## Build and export the deployment image

The Dockerfile builds the API runtime image `starr-claims-copilot:local`. It contains the Python service and local OCR binaries/language data, runs as a non-root user, includes a health check, and excludes claim packs, gold answers, tests, reports, and local secrets from its build context. SQLite and uploaded documents are stored under `/data`; mount persistent storage there. The image defaults to `SOAP_MODE=mock` and `LLM_MODE=disabled`, so it never submits real core decisions or sends claim content to a hosted model.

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

For managed deployment, use a unique image tag/release ID instead of `local`, mount a protected persistent volume at `/data`, inject the first-admin password via the deployment secret mechanism, and place the service behind an HTTPS reverse proxy. Keep the host port loopback-bound unless a reviewed TLS/network policy explicitly requires otherwise. Do not set `SOAP_MODE=external` or enable an external LLM until the real endpoints, India data-residency controls, credentials, WSDL/operation mapping, and security review are supplied. Docker image packaging does not make the current MVP production-ready; the limitations below still apply.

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

Poll the absolute `status_url` returned by the API (local route: `GET /api/eval/claims/{claim_id}/status`). `ready` includes exactly `decision`, `payable_amount`, `fields`, and `fraud_flags`; non-ready results do not leak partial extraction. A query is a completed recommendation and may include a numeric provisional payable. The eval flag array is restricted to the four contract values; internal `tamper_or_quality`/quality diagnostics remain workbench-only. For Compose, external requests use `127.0.0.1:8765`; the worker maps that explicitly allowlisted origin to the private Compose `file-server` service.

The evaluation-only converter `eval.gold_pack.load_root_gold_pack()` reads the actual root `gold_set_20.json` (a top-level list) and `claims_index.json` (a top-level list of claim records). It joins by `claim_id`, resolves files under `claims/<claim_id>/`, preserves every provided payable as `Decimal` including numeric payables on query claims CLM008 and CLM016, and does not invent gold fraud flags (the source gold file has no `fraud_flags` field). Application runtime under `copilot/` never imports or reads this evaluation data.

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

The JSON report includes field precision/recall/F1, exact decision accuracy/confusion (missing/failed decisions count as incorrect), per-claim payable absolute/percentage error and median/P90/share within 2%, and latency median/P90 from intake to `ready`. Fraud precision/recall is calculated only if gold rows provide `fraud_flags`; the current 20-row gold set does not, so the report marks those metrics unavailable rather than assuming no flags. Model/OCR cost rates are configurable with `--model-cost-per-1k-tokens` and `--ocr-cost-per-second`; the current eval status contract exposes neither token counts nor local OCR CPU durations, so unmeasured per-claim costs are reported `null`, not as zero. Disabled-model cost is explicitly zero. Internal per-stage timings and policy version are likewise not exposed through the public eval status contract. Set `LLM_MODE=disabled` for deterministic no-model runs.

An Ollama-compatible client is available for the separate experimental OCR-to-LLM handoff script (`scripts/run_ocr_llm_batch.py`) when `LLM_MODE=ollama`, `LLM_BASE_URL`, and `LLM_MODEL` are configured. The normal API worker and officer workbench do not invoke that handoff, and its output does not drive the deterministic rules engine or payable amount. Keep `LLM_MODE=disabled` for ordinary local/API evaluation; never point the experimental client at an unapproved or non-India-resident model endpoint.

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
- `POST /workbench/claims/{id}/actions` with `approve`, `reject`, `query`, `override`, `request_resubmission`, `accept_field`, or `correct_field`.
- `GET /workbench/claims/{id}/reconciliation`

The HTML queue/detail pages are a local shell over these authenticated APIs. Do not expose it on a network or use real claims until encrypted data stores, retention, authorization review, and audit administration are reviewed. Local `SOAP_MODE=mock` is clearly simulated; setting a different mode currently fails closed because a real SOAP adapter/WSDL mapping has not been supplied.

## Data, privacy, and known limitations

- All application files, derived values, SQLite state, and audit data stay in the local `DATA_DIR`/Compose volume. The API OCR path invokes local PyMuPDF/Tesseract only. The optional experimental Ollama handoff is not part of API processing and must use an explicitly approved local endpoint; no hosted endpoint or model credentials are required by the default profile.
- `.env.example` has only safe local settings; `.env` is ignored. Never reuse sample values outside an isolated machine.
- No request/document contents or SOAP credentials are logged. The evaluation file server suppresses access-path logs.
- This environment was verified to have Python 3.12.7 but no `fitz`, `pytesseract`, Pillow, OpenCV, or `tesseract` executable. OCR execution and image extraction were therefore not validated here. The `.[ocr]` extra declares the Python packages and the Dockerfile installs Tesseract; a local OS Tesseract executable with language data is still needed. If OCR packages/language data are absent, scanned PDFs/images become unresolved rather than fabricated values. Handwriting, Hindi accuracy, OCR confidence scoring, image quality metrics, near-duplicate/tamper detection, and source-image overlays are not complete.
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

Tests cover Decimal policy arithmetic, citations, unresolved-policy safety, URL allowlisting, SOAP mock idempotency, SQLite audit append-only behavior, extraction/classification helpers, worker filename/date/duplicate helpers, workbench auth/actions/path safety, eval/runtime separation, conversion of the actual root gold/index schemas (including invalid-pack errors), metric scoring, and eval API/status response contracts. Dependencies are declared in `pyproject.toml`; OCR libraries are optional extras and the OS Tesseract executable/language packs must be installed separately.

See [CHANGELOG.md](CHANGELOG.md). The implementation intentionally leaves the unprovided 23 Dec change request unimplemented rather than guessing its claim type or co-pay rule.

## Multi-Agent Claim Workflow (English & Hindi)

The repository includes a local-first OCR layer, an LLM settlement handoff layer, and a 4-agent workflow (`copilot/agents/`) inspired by `alisoliman/insurance-multi-agent` for English and Hindi health claims:

- **OCR Layer (`copilot/ocr.py`)**: Extracts text, word-level confidence, and quality bands from PDFs (`pymupdf` + `pytesseract` fallback + `pdftotext` CLI) and images (`pytesseract` + optional OpenCV preprocessing).
- **LLM Handoff (`copilot/llm_handoff.py`)**: Packages extracted claim fields, bill lines, OCR excerpts, policy wording, and deterministic `Decimal`-only rule-engine outputs for LLM settlement reasoning (`LLM_MODE=disabled` by default, or `LLM_MODE=ollama`).
- **Multi-Agent Orchestrator (`copilot/agents/`)**:
  1. `ClaimAssessorAgent` — aggregates OCR text, detects `en` / `hi` (Devanagari) scripts, and extracts structured claim facts.
  2. `PolicyCheckerAgent` — retrieves relevant EN/HI policy clauses via the offline TF-IDF `PolicyRetriever` (`copilot/agents/policy_rag.py`) and runs deterministic adjudication.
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
  - Runs completely offline with `LLM_MODE=disabled` (default) or with a local Ollama instance (`LLM_MODE=ollama`, `LLM_BASE_URL=http://localhost:11434`, `LLM_MODEL=<model>`).
  - For scanned PDFs/images, install the OCR extras (`pip install -e ".[ocr]"`) and ensure the `tesseract` binary (with `eng` and `hin` traineddata) is available on `PATH`.
- **If you later switch to cloud multimodal AI (like `alisoliman/insurance-multi-agent`):**
  - **Azure OpenAI**: `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, and your deployed model name (e.g., GPT-4o / GPT-4.1) — or **OpenAI**: `OPENAI_API_KEY`.
  - **GitHub push access**: Personal access token / SSH key (or authenticated Git credential manager) for `https://github.com/RK-YADAV/Starr_ClaimLens`.

