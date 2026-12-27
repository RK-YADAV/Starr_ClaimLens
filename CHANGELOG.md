# Changelog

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
