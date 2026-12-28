# Changelog

## Unreleased

- Added the OpenAPI 3 schema at `/openapi.json`, grouped endpoint tags, and Swagger UI/ReDoc pages. The production frontend proxy forwards those paths to the backend.
- Added an advisory correctness judge after claim processing and re-evaluation, with an overall score and dimension scores in the claim view and trace. The judge does not change deterministic claim decisions.
- Added per-page prompt-injection scan findings for uploaded evidence and trace metadata for scan status and available OCR confidence. Document text stays untrusted in AI prompts.
- Improved calculation-trail rationales so each line explains its own rule and values, and expanded the README and architecture reference for local development and deployment.
- Made policy data configurable with `POLICIES_DIR`, removed policy files from the backend image, and made the claims-file server an optional Compose evaluation profile.

## 2026-12-27 — Safety, policy versions, and SOAP integration

- Improved OCR label handling, policy-card classification, common name/diagnosis repair, and exact duplicate-bill handling; missing support documents remain visible without automatically forcing query, while missing diagnosis still does.
- Added admission-date policy selection, per-version wording files and hash locks, a version check/create CLI, and a guide for releasing future policy changes. Unknown rule fields now route to query.
- Added settlement-state guards, same-key retry behavior, approval-time balance checks, and transactional protection against multiple concurrent approvals. Core policy refresh preserves officer network status and corrected fields.
- Connected the eval helper to the configured SOAP HTTP mode and normalized SOAP policy dates. The sandbox returned all 58 indexed policies with start dates; no claim decisions were sent.
- Why: improve document and decision quality, apply future rule changes without changing queued claims, and make core settlement retries safe.
- Shipped 2026-12-27. Golden decision accuracy moved from 2/20 (10%) to 14/20 (70%); payable coverage moved from 11/20 to 20/20 and all final payables were within 2%. Six `approve`/`partial` gold-label differences remain because the existing thresholds were intentionally unchanged. The M7 regression evaluation remains 5/5.

## 2026-12-27 — M7 dated policy rules

- Added admission-date policy version selection: existing claims admitted through 2026-12-31 remain on v1; v2 starts 2027-01-01. Missing dates route to policy-version review instead of guessing.
- Added deterministic day-care classification, skipped room-rent proportionate deduction for v2 day-care claims, and added a 15% non-network co-pay after other deductions with a 30% combined age/network cap.
- Added workbench claim type display and an officer control for unknown hospital network status, plus audit logging and reevaluation when status is set.
- Why: implement Starr Health’s M7 policy-year changes while preserving the rules for claims already in the queue.
- Shipped 2026-12-27. The M7 regression eval passed 5/5; the golden eval completed 20/20 ready, with 10% decision accuracy and 7/11 scored payables within 2% due to the existing incomplete product/member mapping.

## 2026-12-24 — Test coverage expansion

- Added unit/API tests for SOAP mock idempotency, append-only audit DB, BillLine validation, pipeline classify/extract helpers, worker filename/date/duplicate helpers, ingestion DNS/path edges, policy temp-dir load failures, rule approve/copay-age/`_add_months` edges, auth lockout/idle expiry, workbench field actions/file path safety, eval-hook disable/duplicate conflict, and gold-pack validation errors.
- Documented a known extractor quirk: date years on bill pages can be misread as line amounts; covered by a regression test.
- Overall line coverage for `copilot` + `eval` raised from ~68% to ~74% (66 passing tests).

## 2026-12-24 — Local-first MVP

- Added a FastAPI intake/status API, SQLite-backed durable queue and local file storage.
- Added deterministic extraction when local OCR/text tooling is available; unresolved fields and policy mappings route to officer query.
- Added a `Decimal`-only rule engine, provenance/evidence records, review flags, append-only audit events, workbench endpoints/UI, and a simulated idempotent core adapter.
- No change-request-specific claim type or co-pay rule was added; no authoritative change request is present in the workspace.
- Declared SQLAlchemy, OCR/image-processing, pytest, and HTTP test dependencies in `pyproject.toml`.
- Added an evaluation-only loader for the actual root top-level-list gold/index files; it preserves query payable amounts and leaves unavailable gold fraud labels unspecified.
- Verified pytest against the local suite; OCR was not run because the environment lacks the OCR packages and Tesseract executable.
- Added an eval-only API runner with scoring/report output for the actual root gold/index files; verified a complete 20-claim local API run (20 `ready`, no request failures) with OCR unavailable, so no extraction accuracy claim is made.
