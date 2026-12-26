# Starr ClaimLens — Proposed Architecture (Dual-Deployment Foundry Stack)

- **Foundry Project:** `rshnkrydv-6170` (`rshnkrydv-6170-resource`)
- **Subscription:** Azure subscription 1 (`4bdb1869-57e9-4750-b6f5-b9ff607523e5`)
- **Active Deployments (`GlobalStandard`):**
  - `gpt-4.1-mini` — Tier 2 vision extraction + post-adjudication bilingual (EN/HI) notices & explanations (`southindia` quota limit `200.0`)
  - `text-embedding-3-small` (v1, `500,000` TPM / `3,000` RPM, `8,191` token input limit) — hybrid semantic policy retrieval (`DefaultV2` guardrails)

## 1. Architectural Principles
1. **Deterministic core first:** All monetary calculations (`Decimal`), policy rules, fraud/consistency checks, and policy citations remain 100% deterministic in Python.
2. **Tiered extraction, no separate `FormRecognizer` resource:** Use `pypdfium2` locally for embedded PDF text and rendering, run local **RapidOCR** on scanned/table-heavy/low-confidence pages first, and route only weak pages to **`gpt-4.1-mini` vision** when configured.
3. **Hybrid policy retrieval with strict citations:** Pair deterministic/TF-IDF lookup with **`text-embedding-3-small`** over section-chunked policy PDFs (300–800 tokens/chunk) while keeping exact `section_id`, `page_number`, and `raw_text` metadata bound to every result.
4. **Strict LLM boundary:** `gpt-4.1-mini` handles **only** Tier 2 visual-to-JSON extraction and post-adjudication bilingual (EN/HI) notice/explanation drafting. It never computes payable amounts or overrides policy rules.

## 2. End-to-End Pipeline

### Stage 1: Ingestion & Tiered Document Extraction (`ClaimAssessorAgent`)
- **Tier 1 (Default — Clean Digital PDFs):** Read embedded text and preserve page/line provenance using `pypdfium2`.
- **Tier 2 (Scanned / Table-Heavy / Low-Confidence Pages):**
  - Render only flagged PDF pages via `pypdfium2`; run local RapidOCR before considering hosted extraction. Images use the same RapidOCR-first page flow.
  - Send only pages still assessed as weak to **`gpt-4.1-mini` (vision)** in bounded batches through `AZURE_OPENAI_ENDPOINT`, using a strict JSON schema for structured fields, line items, and totals.
  - Keep a clean `Tier2Extractor` interface so Azure AI Content Understanding (`prebuilt-read`) or local `PaddleOCR`/`Docling` can be plugged in later if approved. Do not provision or wire a separate Form Recognizer/Document Intelligence resource.

### Stage 2: Hybrid Policy Retrieval & Deterministic Adjudication (`PolicyCheckerAgent` & `RiskAnalystAgent`)
- **Policy Indexing & Retrieval (`PolicyRetriever`):**
  - Chunk policy PDFs by section/clause heading (**300–800 tokens per chunk**, well inside `text-embedding-3-small`'s `8,191`-token limit).
  - Store `section_id`, `page_number`, and `raw_text` alongside each **`text-embedding-3-small`** vector.
  - Use **hybrid retrieval** (TF-IDF/keyword + `text-embedding-3-small` cosine similarity) to surface relevant clauses with exact section/page citations.
- **Deterministic Adjudication & Fraud Checks (Python `Decimal`):**
  - Compute payable amounts, room-rent deductions, co-pay, sub-limits, waiting periods, and non-payable line items.
  - Evaluate consistency/fraud checks: `total_mismatch`, `impossible_dates`, `duplicate_bill`, `name_age_mismatch`.
- **Output:** Immutable adjudication payload (`decision`, `payable_amount`, `deduction_breakdown`, `reason_codes`, `fraud_flags`, `citations`).

### Stage 3: Post-Policy Notice & Explanation Generation
- **Model:** `gpt-4.1-mini` (`Global Standard` on `rshnkrydv-6170`), with the Responses API endpoint loaded from `AZURE_OPENAI_ENDPOINT`.
- **Tasks:** Draft English + Hindi settlement/query notices and plain-language clause explanations strictly from the deterministic payload.
- **Guardrail:** Validate structured decision/payable/reason-code echoes exactly against the immutable payload; reject numeric claims not present in that payload. The generated prose cannot change adjudication.

### Stage 4: Async Worker, Legacy Adapter & Officer Workbench
- **Async Worker & Eval API:** Run jobs asynchronously with bounded retries and idempotency keys; keep `/api/eval/claims` (`queued | processing | ready | failed`) behind an environment flag.
- **Legacy SOAP/XML Adapter:** Isolate SOAP/XML session handling, retries, and payload mapping behind an adapter boundary.
- **Officer Workbench:** Show *extracted* vs. *calculated* vs. *human-entered* values side-by-side with page-level source highlights and mandatory override reason codes.

## 3. Security & Configuration
- Store `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_CHAT_DEPLOYMENT=gpt-4.1-mini`, and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small` in environment variables (`.env` gitignored; ready for Managed Identity / `DefaultAzureCredential`). Endpoint/key remain blank in `.env.example`.
- Do **not** enable external web search tools on claim data flows, and do not log raw claim PII or unredacted prompts.