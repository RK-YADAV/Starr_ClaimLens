# Starr Health Claims Copilot

**Event:** India AI Open · Round 2 (Forward Deployed Engineer · Scale)  
**Project window:** 21–27 Dec 2026  
**Submission deadline:** Sunday, 27 Dec 2026, 11:59 PM IST  
**Format:** Solo project  
**Evaluation:** 50% live project + 50% 20-minute AI code walkthrough; 100 core points, with up to 30 bonus points, capped at 100.

---

## 1. Business problem

Starr Health processes **40,000 health claims per month**. A claims officer currently reads **10–40 pages per claim**—hospital bills, discharge summaries, prescriptions, lab reports, identity documents, and other supporting records—then applies the insured member's policy, checks for fraud, and decides what to pay.

The current turnaround time is **four days**, and the regulator expects faster decisions. Starr wants a claims copilot deployed into its environment to reduce repetitive work without surrendering the decision, its evidence, or its audit trail to an opaque model.

### Operating constraints

- The insurer's core claims system is a **legacy SOAP/XML service** with **2–6 second** responses and expiring sessions.
- **Claims and policy data must remain in India**, including document storage, processing, model inference, logs, backups, and support access.
- The client may change requirements during the project. A specific change request is expected on **23 Dec at 10:00 AM**.
- The submission must be in a **public GitHub repository created after the brief unlocks**. Do not commit credentials, personal data, or other secrets.

---

## 2. Outcome and system boundary

Build an officer-assistance system that turns a bundle of claim documents into a traceable, reviewable recommendation, then safely hands an approved decision to the insurer's core system.

The copilot is **not** an autonomous claims-settlement authority. Deterministic calculations and policy configuration govern monetary outcomes; an LLM may help interpret ambiguous policy wording, but must return evidence-backed citations and must not invent policy terms. An officer can review, approve, query, reject, or override a recommendation, with the action and its reason recorded.

### Expected end-to-end architecture

```text
Multi-file intake
      │
      ▼
Durable job queue ──► OCR / vision extraction ──► page classification
      │                         │
      │                         ▼
      │                 Structured claim facts
      │                         │
      └── progress / retries    ▼
                    Policy retrieval + clause interpretation
                                  │
                      Deterministic adjudication
                                  │
                       Fraud / quality signals
                                  │
                  Officer workbench + audit trail
                                  │
                  SOAP adapter / reconciliation
                                  │
                         Core claims system
```

Keep the components replaceable and establish explicit boundaries between ingestion, extraction, policy reasoning, calculation, human review, and core-system integration. Long-running document and core-system work must not block a web request.

---

## 3. Mandatory requirements

### M1 — Discovery, architecture, and rollout

Document the problem assumptions, system boundaries, architecture, and a practical rollout plan. The initial pilot must include **five claims officers**.

Define measurable baseline and pilot metrics, such as:

- Median and 90th-percentile time from intake to officer-ready recommendation, and from intake to final decision.
- Extraction quality for key fields and line items, measured against the supplied gold data where available.
- Decision accuracy and payable-amount error against the gold set.
- Officer acceptance, override, query, and rework rates.
- Queue completion, retry, and failure rates; SOAP delivery and reconciliation rates.
- Cost per claim and latency by processing step.

State how each metric will be measured and what result would justify expanding, revising, or stopping the pilot. Identify operational, model, privacy, security, fraud, and integration risks and their mitigations.

**India data residency:** Describe where files, derived text, prompts, model inference, logs, backups, and support access will reside. Use India-region/on-prem components and vendors with an appropriate India processing boundary; verify subprocessors and retention settings. Encrypt data in transit and at rest, restrict access by role, minimize retained data, and avoid sending claim content to services that process or retain it outside India. Keep credentials in deployment secrets or environment variables, never in source control.

### M2 — Document ingestion and extraction

- Accept multiple files for one claim, including scanned PDFs and phone photographs.
- Process asynchronously through a durable queue. Expose useful states/progress, retry transient failures with bounded backoff, and make retries safe against duplicate work.
- Classify pages as **bill, discharge, prescription, ID, or other**.
- Extract structured facts, including patient name, admission date, discharge date, diagnosis, and bill line items with descriptions and amounts; retain the source file and page for each fact.
- Preserve uncertainty rather than silently guessing. Make low-confidence or conflicting fields visible for officer review.
- Handle rotated, low-quality, duplicated, tampered, and handwritten documents as quality risks. Hindi handwriting is a bonus capability, not a mandatory accuracy guarantee.

### M3 — Policy-grounded adjudication

Apply policy rules deterministically, including:

- Proportional room-rent deduction and its effect on linked eligible charges.
- Co-pay, sub-limits, waiting periods, and non-payable items.
- Policy-specific terms and claim facts needed to calculate eligibility and payable amounts.

Use the LLM only to interpret or locate relevant policy clauses when needed. Every interpreted clause must cite the policy wording (document and page/section, with the supporting text or a precise excerpt). Do not use an unsupported model answer as a rule or as a substitute for arithmetic.

Return a **payable amount and a reason for every line item**, showing the applicable rule, calculation, and source evidence. Explain the progression from billed amount to allowed amount, deductions, co-pay, sub-limit effects, and final payable total. Unclear or conflicting evidence should result in an officer query/review rather than fabricated certainty.

### M4 — Fraud and quality signals

Surface evidence-backed signals, not unreviewable accusations. At minimum, detect or flag:

- Duplicate bills, including matching documents across separate claims.
- Impossible admission/discharge dates.
- A mismatch between a bill's stated total and the sum of its extracted lines.
- Name or age inconsistencies between documents.
- Possible tampering or extraction-quality problems where detectable.

For each signal, show what was compared, the affected documents/pages, and enough detail for an officer to verify it. Distinguish a review flag from a confirmed fraud finding.

### M5 — Officer workbench

- Provide a queue of claims with processing/review status and useful sorting or filtering.
- Provide a claim view with extracted fields, documents, page-level source links/highlights, policy citations, line-by-line calculations, and fraud/quality signals.
- Allow an authorized officer to approve, reject, query, or override the recommendation. Require a reason for an override and record the actor, time, prior recommendation, changed value/decision, and reason.
- Show turnaround and workload metrics, including time in queue and time awaiting officer action.
- Make it clear which values are extracted, inferred, calculated, or human-entered.

### M6 — SOAP core integration

Implement an adapter around the supplied SOAP/XML sandbox. Handle session creation/expiry, transient failures, bounded retries, and idempotent submission so a retry does not create duplicate decisions or payments. Record the request/response correlation needed for support without logging secrets or unnecessary document content. Reconcile the submitted decision with the core system's resulting status and surface unresolved discrepancies to an officer.

### M7 — Mid-week change request

At **23 Dec 2026, 10:00 AM**, the portal releases a change request containing a **new claim type and a new co-pay rule**. Incorporate the portal's exact requirements (do not guess the claim type or rule before release), update the relevant policy/rule and workbench paths, add or revise tests/evaluations, and record the change in a changelog. Demonstrate that existing claim behavior remains covered as well as the new behavior.

---

## 4. Provided resources and integration contract

### Claims pack

The pack contains **60 synthetic claims**, scanned PDFs and phone photos, some handwritten, duplicated, or tampered; **three policy wordings**; and a **20-claim gold set** with expected payable amounts and decisions.

- [Download the claims pack](https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832538736-starr_claims_v1.zip)

Use the gold set for reproducible evaluation. Keep evaluation inputs and expected answers separate from runtime decision logic to avoid accidentally hard-coding the answers.

### SOAP sandbox

- **Endpoint:** `https://d1zpa9eaxy19y4.cloudfront.net`
- **Operations:** `/`
- **Username:** `sandbox`
- **Password:** `starr-sandbox`
- **Protocol/behavior:** SOAP/XML; 2–6 second responses; sessions expire.

Treat these as sandbox credentials: configure them outside source control and use environment variables or a secrets manager in deployment.

### Required automated evaluation hook

Keep this API contract **exactly** and enable it with an environment flag on the deployment used by automated tests. The flag's name is implementation-defined. When disabled, the evaluation routes should not be exposed.

**Submit a claim**

`POST /api/eval/claims`

Request body:

```json
{
  "claim_id": "string",
  "policy_number": "string",
  "files": ["<url>", "..."],
  "network": true
}
```

The endpoint downloads the supplied files and queues the claim. It returns a `status_url`:

```json
{
  "status_url": "<url>"
}
```

**Poll claim status**

`GET <status_url>`

The response uses these statuses: `queued`, `processing`, `ready`, or `failed`.

```json
{
  "status": "queued|processing|ready|failed",
  "result": {
    "decision": "approve|partial|reject|query",
    "payable_amount": 0,
    "fields": {
      "patient_name": "string",
      "admission_date": "string",
      "discharge_date": "string",
      "diagnosis": "string",
      "total_billed": 0
    },
    "fraud_flags": [
      "duplicate_bill|impossible_dates|total_mismatch|name_age_mismatch"
    ]
  }
}
```

The listed values define the required decision and fraud-flag vocabulary. The example's numeric and string values illustrate the response shape; return the claim's actual result. A `ready` response must include the result. For non-ready states, provide a status response without presenting an incomplete result as final. Surface terminal processing errors as `failed`.

**Decision meanings**

| Decision | Meaning |
|---|---|
| `approve` | Pay in full |
| `partial` | Pay less than the billed amount |
| `reject` | Nothing payable |
| `query` | Return to an officer for clarification or review |

---

## 5. Good-to-have and bonus

### Good to have

- Reproducible evaluations reporting field-level F1, payable-amount error, decision accuracy, estimated ₹ cost per claim, and latency per processing step.
- An audit trail for every automated recommendation, policy/rule version, officer decision or override, and core-system submission/reconciliation event.

### Bonus (up to 30 points)

- Handwritten Hindi document support.
- Officer chat grounded in one claim's documents, with source citations and no answers beyond the available evidence.
- A Docker Compose installation suitable for an on-premises deployment.

---

## 6. Evaluation rubric

| Area | What evaluators look for | Points |
|---|---|---:|
| Discovery, architecture, rollout | Realistic plan, risks, pilot, and data residency | 8 |
| Extraction pipeline | Field accuracy on hidden claims and asynchronous robustness | 18 |
| Adjudication | Payable-amount accuracy and correct policy citations | 20 |
| Fraud signals | Planted-case detection with few false alarms | 10 |
| Officer workbench | Source highlights, overrides, and turnaround metrics | 12 |
| Core adapter | Session handling, retries, and idempotency | 10 |
| Change request | New claim type and co-pay rule shipped in time, with changelog and updated evaluations | 12 |
| Evals and engineering | Reproducibility, documentation, tests, and deployment quality | 10 |
| Bonus | Any working live bonus feature | Up to 30 |

Core points total **100**. Bonus points are capped such that the final score cannot exceed **100**.

---

## 7. Walkthrough topics

Be prepared to explain:

1. Which decisions are kept out of the LLM, and why?
2. How can an officer trace and trust a payable amount from source document to policy clause to calculation?
3. How did the implementation respond to the mid-week claim-type and co-pay change?

---

## 8. Suggested delivery checklist

- [ ] Public GitHub repository created after the brief unlocks; no secrets or real personal data committed.
- [ ] Architecture, discovery, five-officer pilot, success metrics, risks, and India data-residency approach documented.
- [ ] Async multi-file intake, page classification, structured extraction, progress, and retries implemented.
- [ ] Deterministic adjudication, policy citations, per-line reasons, and officer review implemented.
- [ ] Fraud/quality signals, audit trail, and reproducible gold-set evaluations implemented.
- [ ] Workbench, SOAP session handling, idempotency, retries, and status reconciliation implemented.
- [ ] Exact `/api/eval/claims` test hook available when enabled by an environment flag.
- [ ] Portal change request implemented, changelog updated, and evaluations/tests revised.
- [ ] Deployment instructions and required configuration documented.
