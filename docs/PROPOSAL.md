# Starr Health Claims Copilot: Proposal

**Audience:** Executive review
**Companion document:** `ARCHITECTURE.md` (technical detail)

---

## 1. The problem in brief

Starr Health handles about 40,000 health claims every month. For each claim, a claims officer reads between 10 and 40 pages of paperwork: hospital bills, discharge summaries, prescriptions, lab reports, and identity documents. They then check the policy, look for signs of fraud, and decide how much to pay.

Today this takes four days on average. The regulator expects faster decisions, and the officers spend most of their time on reading and cross-checking rather than on judgment.

## 2. What we propose

We propose a claims copilot that does the reading and cross-checking, and presents the officer with a clear, sourced recommendation. The officer stays in charge of every decision.

The copilot will:

- Accept all the documents for a claim, including phone photos and scans.
- Read them and sort them by type, pulling out the key facts such as dates, diagnosis, and bill items.
- Apply the policy wording to calculate what is payable, line by line.
- Flag possible problems such as duplicate bills, impossible dates, and totals that do not add up.
- Show the officer exactly where each number came from, both the document page and the policy clause.
- Send the officer's approved decision to the insurer's existing claims system.

The copilot will not settle claims automatically. Amounts are calculated by fixed, testable rules, not by an AI model. An AI model may help find the relevant policy wording, but every rule it relies on must point to the text it came from. Where the evidence is unclear, the system asks the officer to review rather than guessing.

## 3. Why we are building it this way

Three principles guide the design, and each addresses a concern leadership is likely to have.

**Money is calculated by code, not by AI.** An AI model can give different answers to the same question on different days and cannot always explain its reasoning. Calculations that affect payments must be repeatable and easy to check. The AI is used only to find the right policy text.

**Every number has a source.** Officers, auditors, and regulators can follow any amount back to the document page and the policy clause behind it. Values the system is unsure of are shown as uncertain, not hidden.

**Officers keep the decision.** Any recommendation can be approved, changed, or rejected. Every change requires a stated reason and is recorded, so accountability stays with people.

## 4. How the work flows

1. A claim and its documents arrive in the system.
2. The system reads and sorts the documents. This takes a few minutes, and the officer is not kept waiting while it runs.
3. The system calculates the recommended payment and runs its checks.
4. The officer opens the claim, reviews the evidence and the flags, and makes the decision.
5. The approved decision is sent to the core claims system. The system then confirms that the core system recorded it correctly.

The officer's time shifts from reading pages to checking a pre-built, sourced summary.

## 5. Data protection and residency

Claim data is sensitive, and it must stay in India. Every part of the system that touches it, including file storage, processing, AI model use, logs, backups, and support access, will run in India-based or on-premises infrastructure. Before any outside vendor is used, we will confirm in writing that claim data stays in India and is not retained beyond the approved period.

Data is encrypted while stored and while moving between systems. Access is limited by role and logged. Passwords and access keys are kept in secure configuration, never in shared code. We will keep only the data we need and delete the rest on a fixed schedule.

## 6. Pilot plan

We propose a controlled pilot before wider rollout.

**Scope.** Five claims officers work with the copilot alongside their normal process for a fixed period. Their decisions remain the official outcome. The copilot's recommendations are compared against theirs and against the known correct answers in a test set of 20 claims.

**What we will measure.** We will track whether the copilot shortens the time to a decision, whether its payment calculations are accurate, how often officers accept its recommendations, how often they change them and why, and how reliably claims flow to the core system.

**Proposed targets for expansion.** These are starting points for leadership to confirm or adjust:

| Measure | Proposed target to expand |
|---|---|
| Median time from intake to officer-ready recommendation | Under 30 minutes |
| Median time from intake to final decision | Under 1 business day (from 4 days today) |
| Payable-amount accuracy against test set | Within 2% on at least 90% of claims |
| Decision accuracy against test set | At least 90% |
| Officer acceptance of recommendations | Above 75%, with reasons recorded for every change |
| Claims successfully delivered to core system without manual repair | At least 99% |
| Fraud flags that prove to be false alarms | Below 20% of flags raised |

If the pilot misses these targets, we will revise the approach and repeat the pilot rather than expand it. If it fails badly on accuracy or data protection, we will stop.

## 7. Risks and how we will handle them

| Risk | What could happen | How we address it |
|---|---|---|
| Poor document quality | Blurry, rotated, or handwritten pages are misread | Quality scoring; uncertain values sent to officers; handwriting support treated as an add-on |
| Incorrect payment | A wrong amount is recommended and approved | Fixed calculation rules; full calculation trail; officer approval required |
| Wrong policy reading | The AI misreads a policy clause | AI can only point to clause text; every clause is shown to the officer; unclear clauses go to query |
| Data leaves India | Claim data is processed outside the approved boundary | India-only infrastructure and vendor checks before use; regular verification |
| Core system failure | Slow responses or dropped connections cause duplicate or missing payments | Safe retries that cannot duplicate payments; reconciliation of every submission |
| Fraud false alarms | Honest claims are slowed by incorrect flags | Flags are review prompts only; false-alarm rate tracked as a pilot measure |
| Changing requirements | A mid-project change disrupts the work | Versioned rules so changes do not disturb existing claims; changelog for every change |
| Officer resistance | Staff do not trust or use the tool | Officers help shape the workbench during the pilot; overrides are easy and their reasons are recorded |

## 8. Cost

Cost is driven mainly by the AI and document-reading services and by the infrastructure to run them. We will report cost per claim during the pilot, which lets leadership compare it directly with current handling cost. Final figures depend on the hosting option chosen, since India-based and on-premises options differ in price. **[To be filled after vendor selection]**

## 9. Why each requirement matters

| Requirement | Plain-language reason |
|---|---|
| Plan, architecture, and pilot | We know what success looks like before we start, and we test on a small group first |
| Reading multiple documents | Claims arrive as a mixed bundle, not as neat files |
| Reliable background processing | Reading documents takes time; work must not freeze the screen or get lost if something fails |
| Sorting and extracting facts | Officers spend most of their time finding the same facts in different places |
| Rule-based payment calculation | Payment decisions must be consistent and explainable |
| Policy citations | Every payment reason points to the written policy |
| Fraud and quality flags | Catches obvious problems early, while leaving the judgment to people |
| Officer workbench | Gives officers one place to review evidence, decide, and record their reasons |
| Core system connection | The copilot's decisions must actually reach the system that pays claims |
| Change handling | Business rules will change, and the system must adapt without breaking old decisions |
| Evaluation against known answers | Shows whether the copilot is accurate before anyone relies on it |

## 10. Decisions needed from leadership

1. **Approve the pilot** with five claims officers for a fixed period.
2. **Confirm the accuracy and time targets** in section 6, or set different ones.
3. **Approve the India-only hosting boundary** and authorize the vendor review needed to confirm it.
4. **Set the retention period** for claim documents and derived data.
5. **Name an accountable owner** for the pilot and for the decision to expand.
6. **Confirm the review route for the mid-week change request** due on 23 December, so requirements are captured the same day they arrive.