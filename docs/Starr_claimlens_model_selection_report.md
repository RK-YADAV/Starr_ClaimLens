# Starr ClaimLens — Model Selection, Cost Analysis & Architecture Improvement Roadmap (v2)

> **Superseded historical report:** Its project, quota, OCR, and model recommendations are not current. Do not implement its references to other Foundry projects or models. The active architecture is [PROPOSAL_ARCHITECTURE.md](PROPOSAL_ARCHITECTURE.md): pypdfium2 + RapidOCR, `gpt-4.1-mini` for weak-page vision and post-adjudication language, and `text-embedding-3-small` for hybrid policy retrieval.

**Prepared for:** India AI Open · Round 2 (Forward Deployed Engineer · Scale)  
**Date:** December 25, 2026  
**Source:** Microsoft Foundry Catalog, Model Leaderboard, Compare Models & Azure OpenAI Pricing (South India)  

---

## 1. Executive Summary

* **Project Availability Update:** In the Microsoft Foundry project (`rshnkrydv-4979`), `gpt-6-luna` was hidden under the `Available in my project` filter (quota/access not yet enabled). While `gpt-6-luna` remains the top catalog benchmark winner (`0.79` quality, `$3.68` benchmark cost, `198 tok/s`), **`gpt-5.4-nano`** and **`gpt-5.4-mini`** are already deployable in the project today.
* **Immediate Production Recommendation (Deployable Now):** Use **`gpt-5.4-nano`** (`$0.20 / $1.25` per 1M tokens) as the high-volume default for extraction, classification, and bilingual EN/HI notices, escalating **only** ambiguous policy clauses or low-confidence pages to **`gpt-5.4-mini`** (`$0.75 / $4.50` Global; `$0.90 / $5.40` Data Zone).
* **Hybrid Extraction & Static Policy Core:** Keep clean digital PDFs on free deterministic `PyMuPDF`, process scanned/image pages in **parallel micro-batches of 1–5 pages** (avoiding the 24-hour Batch API for live claims), and pre-compile static policy wordings into **versioned deterministic rules (`copilot/rules.py`) + local RAG/embeddings** with prompt caching.
* **Future Improvement Plan:** Added a structured 4-phase engineering roadmap covering immediate hardening, RAG/caching upgrades, India-resident model optimization, and enterprise observability/scale.

---

## 2. Operating Constraints & System Boundaries

| Constraint | Requirement | Impact on Architecture & Model Choice |
|---|---|---|
| **Volume & Scale** | 40,000 health claims/month, 10–40 pages per claim | Demands low per-claim token cost, async queuing, and high throughput |
| **India Data Residency** | Storage, processing, inference, logs, and backups must remain in India | Verify Data Zone / Regional SKU availability (avoid out-of-region US endpoints or unverified Global failover) |
| **Deterministic Adjudication** | Room-rent deductions, co-pay, sub-limits, waiting periods, non-payable items | 100% handled in Python (`copilot/rules.py` using `Decimal`); never delegated to an LLM |
| **Legacy Core System** | SOAP/XML service with 2–6s response times and expiring sessions | Decoupled async worker + idempotent SOAP adapter with bounded retries |
| **Human-in-the-Loop** | Copilot assists officers; never an autonomous settlement authority | Every extracted field, clause citation, and fraud flag must retain page-level provenance |

---

## 3. Why Pure OCR Alone Is Not Reliable

While `PyMuPDF` + `pytesseract` (`eng+hin`) works well for clean digital PDFs, it breaks down on real-world health claim bundles:

* **Tables & Multi-Column Bills:** Flattening rows and columns detaches descriptions from amounts, triggering false `total_mismatch` flags.
* **Phone Photos & Skewed Scans:** Rotation, shadows, and creases sharply degrade Tesseract character accuracy.
* **Handwriting (English/Hindi):** Poor reliability on cursive and Devanagari handwriting.
* **Visual Tampering & Stamps:** OCR cannot flag overwritten numbers, pasted stamps, or mismatched fonts.

**Solution:** Keep `PyMuPDF` as Tier 1 (zero latency, zero cost, exact text provenance) and route only scanned, rotated, handwritten, or low-confidence pages to a vision-capable LLM (`gpt-5.4-nano` / `gpt-5.4-mini`, or `gpt-6-luna` once quota is enabled).

---

## 4. Model Leaderboard & Availability Snapshot

| Model | Project Status | Quality (↑) | Safety / Attack Success (↓) | Throughput (tok/s ↑) | Benchmark Cost (↓) | Notes |
|---|---|---:|---:|---:|---:|---|
| **`gpt-6-luna`** | Check `All models` / Quota | **0.79** | **0.50%** | **198** | **$3.68** | Best catalog benchmark; South India; image input |
| **`gpt-5.4-nano`** | **Available in project** | 0.64 | 0.61% | **177** | **$9.29** | ~5× cheaper benchmark cost than `5.4-mini`; GA; 400k ctx |
| **`gpt-5.4-mini`** | **Available in project** | **0.67** | **0.00%** | 142 | $46.85 | #1 safety tie; Data Zone SKU available; GA; 400k ctx |
| `DeepSeek-V4.1-Flash` | Check `All models` | **0.82** | 1.50% | 83 | $8.54 | High quality, but text-only in Compare view |
| `o4-mini` | Catalog | 0.69 | 2.33% | 52 | $36.16 | Slow throughput |
| `gpt-4.1` | Available (Legacy) | 0.64 | 9.83% | 95 | $85.94 | ~23× costlier than `gpt-6-luna`, older cutoff |
| `deepseek-v3.1` | Catalog | 0.65 | 40.50% | 91 | $25.50 | Poor safety score |
| `o3-mini` | Catalog | 0.61 | 4.83% | 131 | $91.16 | Expensive for this workload |

---

## 5. Azure OpenAI Token Pricing & 50-Page Cost Analysis

From the **Azure OpenAI Service Pricing** page (USD per **1M tokens**):

| Model / Deployment | Input | Cached Input | Output | Batch API (24h, 50% off) |
|---|---:|---:|---:|---|
| **`gpt-5.4-nano` (Global)** | **$0.20** | **$0.02** | **$1.25** | — |
| **`gpt-5.4-mini` (Global)** | **$0.75** | **$0.08** | **$4.50** | In: `$0.38` · Cached: `$0.04` · Out: `$2.25` |
| **`gpt-5.4-mini` (Data Zone)** | **$0.90** | **$0.09** | **$5.40** | — |

### Context Window & Token Budget for a 50-Page Claim
Both `gpt-5.4-nano` and `gpt-5.4-mini` support a **400,000-token context window** and **128k max output**:
* **Clean text PDFs (50 pages):** ~500–800 tokens/page → **25,000–40,000 tokens**
* **Scanned / phone photo pages (50 pages):** ~1,000–1,600 tokens/page → **50,000–80,000 tokens**
* **Structured JSON Output + Bilingual Notice:** ~**3,000–8,000 tokens**

### Estimated Cost per 50-Page Claim (~70k input, ~5k output)
| Model / Tier | Calculation | Est. Cost / Claim (USD) | Est. Cost / Claim (₹) | Est. Monthly (40k Claims) |
|---|---|---:|---:|---:|
| **`gpt-5.4-nano` (Global)** | `(0.07 × $0.20) + (0.005 × $1.25)` | **~$0.020** | **~₹1.70** | **~$800 / mo** |
| **`gpt-5.4-mini` (Global)** | `(0.07 × $0.75) + (0.005 × $4.50)` | **~$0.075** | **~₹6.40** | **~$3,000 / mo** |
| **`gpt-5.4-mini` (Data Zone)** | `(0.07 × $0.90) + (0.005 × $5.40)` | **~$0.090** | **~₹7.65** | **~$3,600 / mo** |

*(Keeping clean digital PDFs on free `PyMuPDF` cuts LLM page volume by an additional **40–60%**, lowering effective monthly spend proportionally.)*

### Batching Strategy
* **Do NOT use Azure's 24-hour Batch API** for live claims—it adds up to 24h latency and breaks fast officer-ready SLAs.
* **DO use parallel micro-batching (1–5 pages/call)** inside `worker.py` for scanned/low-confidence pages: avoids "lost in the middle" line-item drops, enables cheap single-page retries on timeout, and guarantees exact page-level provenance.

---

## 6. Static Policy Documents: Determinism + Hybrid RAG + Caching

Because policy wordings change rarely, **never pass entire policy PDFs into the LLM on every claim**:

1. **Compile Once into Versioned Rules (`copilot/rules.py`):** Store room-rent caps, proportional deduction formulas, co-pay %, sub-limits, waiting periods, and non-payable item lists as versioned JSON/YAML configs executed strictly in Python `Decimal`. Zero LLM cost and instant updates for mid-week change requests.
2. **Offline Indexing & Local Hybrid RAG:** Chunk policy PDFs by **page and section** (`policy_number`, `page`, `section`, `verbatim_text`). Index locally with offline TF-IDF (`PolicyRetriever`) and/or local embeddings so policy data stays inside the India boundary. Retrieve only the **top 3–5 clauses** (~1.5k–3k tokens) per claim.
3. **Prompt Caching (90% Input Savings):** Keep system instructions and structured policy definitions stable so repeated requests hit **Cached Input** pricing (`$0.02/1M` on `nano`, `$0.08/1M` on `mini`).

---

## 7. Multi-Agent Model Assignment

| Agent | Recommended Engine / Model | Responsibilities |
|---|---|---|
| **`ClaimAssessorAgent`** | `PyMuPDF` (Tier 1) + **`gpt-5.4-nano`** (Tier 2) | Digital PDFs stay on `PyMuPDF`. Scanned bills, photos, tables, handwriting, and page classification route to `gpt-5.4-nano` in 1–5 page micro-batches. Escalate low-confidence/tampered pages to `gpt-5.4-mini` (or `gpt-6-luna` once enabled). |
| **`PolicyCheckerAgent`** | Local TF-IDF/RAG + **`gpt-5.4-mini`** + `copilot/rules.py` | 100% of math runs in deterministic Python (`Decimal`). Use `gpt-5.4-mini` *only* on ambiguous EN/HI policy clauses from top-K retrieved hits, requiring verbatim page/section citations. |
| **`RiskAnalystAgent`** | **Deterministic Python** (+ optional **`gpt-5.4-mini`**) | Runs `total_mismatch`, `impossible_dates`, `duplicate_bill`, and `name_age_mismatch` deterministically. Optional vision check only for secondary visual tampering review flags. |
| **`CommunicationAgent`** | **`gpt-5.4-nano`** | Drafts bilingual (EN + HI) settlement or query notices strictly from the already-computed `decision`, `payable_amount`, and `reason_codes`. |

---

## 8. Future Plan for Improvement of Current Architecture

A pragmatic, phased roadmap to evolve **Starr ClaimLens** from a solid Round 2 submission into a production-grade insurer platform:

### Phase 1: Immediate Stabilization (Days 1–7 / Submission Readiness)
* **Hybrid Tiered Ingestion:** Implement `PyMuPDF` → quality/confidence gate → `gpt-5.4-nano` parallel micro-batching (1–5 pages) with strict Pydantic JSON schemas and page-level provenance.
* **Exact Contracts & Reliability:** Finalize `/api/eval/claims` (`queued | processing | ready | failed`), durable queue retries with exponential backoff, and idempotent SOAP sandbox integration (session refresh + correlation IDs without logging secrets/PII).
* **Baseline Gold-Set Telemetry:** Instrument step-level latency, token usage, estimated ₹ cost/claim, field-level F1, and payable-amount error on the 20-claim gold set.

### Phase 2: Retrieval, Accuracy & Cost Optimization (Weeks 2–4 / Pilot with 5 Officers)
* **Upgrade Policy Retrieval to Hybrid RAG:** Combine offline TF-IDF (`PolicyRetriever`) with a local India-resident dense embedding index + BM25/RRF fusion (and optional `Cohere-rerank-v4.0-fast` in Azure India) to boost recall on bilingual EN/HI clauses.
* **Enable Prompt Caching & Confidence Routing:** Cache static system prompts/policy rubrics (90% input discount) and add an automated escalation threshold so only uncertain pages hit `gpt-5.4-mini`.
* **Request `gpt-6-luna` Quota in South India:** Once enabled in the project (`rshnkrydv-4979`), benchmark it head-to-head against `gpt-5.4-nano`/`mini` on the gold set to unlock higher quality (`0.79`) at lower cost.
* **Human-in-the-Loop Feedback Loop:** Capture every officer override (actor, timestamp, prior value, new value, reason) as structured evaluation pairs for regression testing.

### Phase 3: Advanced Vision, Fraud & Language Capabilities (Months 2–3)
* **Dedicated Table & Document Layout Engine:** Benchmark `mistral-document-ai-2512` (Azure-hosted) or layout-aware table parsers against VLM extraction on dense multi-page hospital bills to minimize false `total_mismatch` flags.
* **Cross-Claim Fraud Graph:** Upgrade duplicate detection from exact/hash matching to perceptual image hashing (pHash) + fuzzy line-item similarity across historical claims to detect altered or recycled bills.
* **Handwritten Hindi (Devanagari) Fine-Grained Pipeline:** Add deskewing/denoising OpenCV preprocessing paired with targeted VLM prompting and confidence bands specifically calibrated for handwritten Hindi prescriptions and bills.
* **Claim-Grounded Officer Chat:** Add a citation-locked Q&A panel over a single claim's indexed pages that refuses to answer beyond verifiable document evidence.

### Phase 4: Enterprise Scale & Governance (Months 4–6 / Production Rollout)
# Superseded historical report

> This archived report contains model, project, and quota recommendations that are no longer approved. Do not use it to configure or route ClaimLens traffic. The current approved dual-deployment stack and its strict usage boundaries are documented in [MODEL_SELECTION.md](./MODEL_SELECTION.md) and [PROPOSAL_ARCHITECTURE.md](./PROPOSAL_ARCHITECTURE.md).

* **Strict India-Only Landing Zone:** Enforce private endpoints, VNet integration, customer-managed encryption keys (CMEK), RBAC, and zero-retention logging within Azure India regions (or on-prem Docker Compose / local Ollama fallback).
* **Durable Queue & Storage Migration:** Replace SQLite with PostgreSQL (pgvector) + Redis/Celery or Azure Service Bus (India region) to safely handle 40,000+ claims/month and concurrent officers.
* **Automated Drift & Regression Monitoring:** Schedule nightly CI evaluations against an expanded gold set (covering policy updates and seasonal claim surges) with alerts on F1 drops, payable-amount variance, or SOAP reconciliation failures.
* **Model Router & Resilience:** Implement a lightweight circuit-breaker router (`gpt-5.4-nano` ↔ `gpt-5.4-mini` ↔ local fallback) to survive API throttling or regional outages without halting officer queues.
