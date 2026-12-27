# ClaimLens (main): fix the policy workflow (change specification for the coding agent)

**Repo:** `RK-YADAV/Starr_ClaimLens`, based on `origin/main` @ `8368d65`. **Scope:** plan rules (`copilot/plan_rules.py`, `policies/*/v1/*`, `scripts/build_policy_clauses.py`), core policy lookup (`copilot/soap.py`, `copilot/evaluate.py::apply_core_policy`, `soap_mock/`), and the policy fields in `copilot/structured.py`. **Out of scope:** OCR (covered by `CLAIMLENS_OCR_ENHANCEMENT_CHANGES_PROMPT.md`), LLM/gateway, UI layout.

Every bug below was reproduced against `8368d65`. "Repro" shows the observed result.

---

## Part A: Plan rules and citations

### P1: Never invent a citation; unresolved clauses must stop auto-payment

**Bug.**
* `plan_rules._resolve_clause` returns a made-up `ClauseRef(quote="Section 4.4")` when the section isn't in `clauses.json`.
* `PlanDefinition.unresolved_rules` is never filled.
* `adjudicate_plan` never checks it.

**Repro:**
* all three plans cite co-pay clause `4.4`, **which does not exist** (co-pay is §6.1 in every wording);
* `coverage_clause` is `1.1` (the definition of hospitalisation); coverage is §2.1;
* `load_plan("senior").copay_clause.quote == "Section 4.4"` and `unresolved_rules == ()`, so every senior co-pay is deducted with a fake quote, and that quote reaches the officer view and the claimant letter.

**Change**
1. `_resolve_clause`: return `None` and append `UNCITED_CLAUSE:<rule>:<section>` to `unresolved` when the section is missing or its quote is empty. Never build a placeholder quote.
2. `load_plan` fills `unresolved_rules`. It also treats it as an error if a rule has a value (percent, limit, cap, keywords) but no clause.
3. In `adjudicate_plan`, if `plan.unresolved_rules` is non-empty, add `POLICY_RULE_UNRESOLVED:<item>` reasons and set `payable_amount=None`, which gives decision `query`.
4. Fix all three `rules.yaml`: set `coverage_clause: "2.1"` and `copay.clause: "6.1"` (family's §6.1 reads "No co-payment applies", so cite it with percent 0). Add `sum_insured_clause: "1.3"` (used in P3).
5. Add a test that loads every plan and asserts that every `ClauseRef.quote` appears word for word in that plan's `clauses.json`, and that `unresolved_rules == ()` for the shipped plans.

### P2: Room rent: never use the whole room charge as the daily rate

**Bug.** `structured.parse_room` returns `rate = line.amount` when the number of days can't be read, so the whole room charge is treated as one day's rent.

**Repro:** Smart plan, sum insured ₹5,00,000 (limit ₹5,000/day), room rent ₹30,000 for 6 days at ₹5,000/day, but "x 6" not captured $\rightarrow$ room rate ₹30,000 $\rightarrow$ ratio 0.1667 applied to room, nursing etc. $\rightarrow$ **payable ₹11,100 of ₹40,100** (correct: ₹40,100, no deduction).

**Change**
1. Get the daily rate in this order:
   * (a) the stated `@ Rs X/day` on the bill (room line or the `Room:` header);
   * (b) `amount / days`, with days from `x N`, `N days`, or admission$\rightarrow$discharge (nights = discharge $-$ admission, minimum 1);
   * (c) otherwise unknown.
2. If the rate is unknown, add `POLICY_CONTEXT_UNAVAILABLE:room_rate` and **skip the proportional deduction** (`query`), instead of guessing.
3. If two of (a), (b) and the date-derived nights disagree, add `EXTRACTION_UNCERTAIN:room_rate` (the OCR prompt's validator raises; here, just don't compute on conflicting values).
4. Mixed stays: compute the ratio **per room line**, ICU lines against the ICU limit and normal lines against the normal limit. Apply the proportional deduction (§4.2) using the normal-room ratio, unless the only room lines are ICU. Record both ratios in the calculation step.
5. Write `room_rate_source` (`stated` | `amount_over_days` | `dates`) into the calculation step's inputs.

### P3: Cap the payout at the sum insured (§1.3)

**Bug.** There is no sum-insured cap. **Repro:** sum insured ₹20,000, admissible bill ₹40,100 $\rightarrow$ `approve ₹40,100`.

**Change**
* After co-pay, cap at `available_sum_insured` (initially `sum_insured`).
* Add a calculation step `sum_insured_cap` citing §1.3.
* If `sum_insured` is unknown $\rightarrow$ `POLICY_CONTEXT_UNAVAILABLE:sum_insured` $\rightarrow$ `query`.
* Add `available_sum_insured = sum_insured - sum of approved payable amounts on the same policy number within the policy year`, read from `claims` where the decision is approve or partial and the core system has accepted it. This matters for **Family Floater**, where the sum insured is shared. If the policy year can't be determined (no start date), cap at `sum_insured` and add the informational reason `SUM_INSURED_BALANCE_UNVERIFIED`. Don't block on it.

### P4: Plan name matching must not pick a plan from a partial name

**Bug.** `plan_for_name` accepts `key in candidate`, so a short or partial OCR read matches the first plan checked. **Repro:** `plan_for_name("Starr") -> smart`.

**Change**
* Accept a match only if the full candidate (letters only) is inside the card text, **or** the fuzzy similarity is $\ge 0.85$ (`difflib.SequenceMatcher` on the letters-only forms) and clearly better (by $\ge 0.1$) than the next plan.
* Drop generic aliases like `"Family"` from `plan_names`.
* If the result is ambiguous, return `None`. The caller then adds `POLICY_CONTEXT_UNAVAILABLE:plan_name`, and the core system's plan name (Part B) is used if present.

### P5: Accident detection and waiting periods

**Bug.**
* Accidents are detected only from the `History:` text, never from the diagnosis.
* `accident_keywords` in all three plans is `[road traffic accident, rta, accident]`.

So a "Fracture of radius" claim without a history line is treated as an illness and gets the 30-day initial waiting period (§3.1 says it "does not apply to accidents").

**Change**
* Check diagnosis, procedure **and** history. Extend the keywords to `accident, accidental, fracture, road traffic, rta, injury, trauma, burn, fall` (word-boundary regex).
* Specific waiting-period diagnoses: match with word boundaries (not substring), and include the variants the wording implies (`kidney stone(s)`, `renal calculus/calculi`, `nephrolithiasis`, `ureteric calculus`, `total knee replacement`, `tkr`).
* Keep main's conservative behaviour: when the policy start date is unknown, a non-accident claim stays `query` (`POLICY_CONTEXT_UNAVAILABLE:waiting_period:<rule>`). Show it to the officer as "Waiting period can't be checked: policy start date not available from the core system", not as a generic query.

### P6: Clause text must stop at the next clause

**Bug.** The quotes in `clauses.json` run into the next clause or heading. For example, §1.1 includes "1.2 Network hospital... 1.3 Sum insured... 2. Coverage", and §4.3 ends with "5. Exclusions". The officer view and the letters therefore quote text that isn't part of the clause.

**Change.** In `scripts/build_policy_clauses.py`, split on every `\d+\.\d+` sub-section and on top-level headings `^\d+\.\s+[A-Z]`. Store `section`, `title`, `quote` and `page`, plus the **wording PDF's SHA-256**. `load_plan` compares that hash with the PDF on disk and adds `CLAUSE_INDEX_STALE` to `unresolved_rules` on a mismatch. Regenerate all three `clauses.json`.

### P7: Rules the wording states but the code ignores (flag for review, don't auto-decide)

* §1.1 minimum 24-hour stay: admission date == discharge date, and the procedure is not a day-care procedure $\rightarrow$ reason `HOSPITALISATION_UNDER_24H_REVIEW` (`query`). Annexure II isn't in the pack, so don't invent a day-care list. Allow a configurable `day_care_procedures: []` in `rules.yaml`, empty by default.
* §7.1 documents within 30 days of discharge: if the claim's `created_at` is more than 30 days after discharge $\rightarrow$ informational reason `LATE_SUBMISSION_REVIEW`.
* §7.1 required documents: final bill, discharge summary, prescription, investigation report, member ID. For each missing type, add `MISSING_DOCUMENT:<type>` as informational, and list them in the officer view and the query letter.

---

## Part B: Core policy lookup (SOAP)

### P8: Policy data must be available in the default (mock) mode

**Bug.** `soap.start_integration()` runs only when `SOAP_MODE=http`, and `sync_policies` runs only inside that loop. In the default `SOAP_MODE=mock`, `core_policies` is never filled, so `apply_core_policy` always returns `None` and no claim ever gets a start date, core plan or core DOB.

**Change**
* Introduce a `PolicySource` interface: `HttpCorePolicySource` (existing `CoreClient.get_policy`) and `LocalPolicySource`, which reads `data/soap_mock_policies.json`, the same file the stand-in serves.
* `SOAP_MODE=mock` uses the local source; `http` uses the SOAP call.
* Run `sync_policies` in both modes (a lightweight thread in mock mode, or on demand from the evaluator).
* Mark records `simulated=1` in mock mode and show "simulated core data" on the claim.

### P9: Look up before deciding, and re-evaluate after a sync

**Bug.** The worker evaluates a claim at ingest, while `sync_policies` runs up to `SOAP_POLL_SECONDS` later and never re-evaluates. Claims therefore keep decisions made without core data until someone presses re-evaluate.

**Change**
1. In `evaluate_claim` (worker, upload, re-evaluate), if there is no cached record or it is stale, make a **single synchronous lookup** (timeout $\le 5\text{ s}$, one retry) before adjudicating. On failure, carry on with `CORE_POLICY_LOOKUP_PENDING` (`query`).
2. After `sync_policies` stores a new or changed record, re-evaluate every `ready` claim on that policy number. Write a `core-policy-sync` audit entry recording what changed (fields and decision before/after).

### P10: Make the sync robust

**Bugs.**
* Policy numbers aren't normalised (`UPPER(TRIM())`) in the sync query, the insert or `apply_core_policy`.
* Errors other than `POLICY_NOT_FOUND` are swallowed and leave no row, so failing policies are picked again on every poll.
* The batch is `LIMIT 20` with no ordering, so more than 20 permanently failing numbers starve every other policy.

**Change**
* Normalise policy numbers everywhere (`strip().upper()`).
* Store `lookup_status='error'` with `error_code`, `attempts` and `next_attempt_at` (exponential backoff, capped at 1 h).
* Select `ORDER BY next_attempt_at NULLS FIRST` and skip rows whose `next_attempt_at` is in the future.
* Never log the session token or the full response.

### P11: Don't default the policy status to ACTIVE

**Bug.** `get_policy` sets `policy_status = ... or "ACTIVE"`, so a missing status counts as active.

**Change.** Store `None` when the status is missing. `apply_core_policy` then adds `POLICY_STATUS_UNKNOWN` (`query`). Only an explicit `ACTIVE` passes.

### P12: Card vs core comparison must allow for OCR variants

**Bug.** `apply_core_policy` compares card and core values with a plain `strip().casefold()`. OCR-glued values (`StarrSmartHealth`, `DineshNaidu`), formatted sums insured (`Rs 500,000` vs `500000.00`) and differently formatted DOBs all raise false `CORE_POLICY_MISMATCH:<field>`.

**Change.** Compare per field type:
* **names and plan:** letters only, with OCR confusables folded (`rn`$\rightarrow$`m`, `0`$\rightarrow$`o`, `1`$\rightarrow$`l`, `i`$\rightarrow$`l`, accents stripped). Allow edit distance $\le 1$ for names.
* **sum insured:** parse both with `parse_money` and compare as `Decimal`.
* **DOB:** parse both with `parse_date` and compare ISO dates.
* **policy number:** fold `O`$\rightarrow$`0`, `I`$\rightarrow$`1`, `S`$\rightarrow$`5`.

When the values really differ, the **core system wins for adjudication** (it is the system of record). Keep the card value in `compared_values`, and raise `CORE_POLICY_MISMATCH:<field>` for review. Record `policy_context.sources[field] = "core" | "card"` for every policy field.

### P13: Recompute what depends on a value the core system supplies

**Bug.** `member_age` is computed from the card DOB during extraction. When the card DOB is missing and the core system supplies it, `member_age` stays `None`, so `POLICY_CONTEXT_UNAVAILABLE:copay_age` remains (and co-pay is skipped) even though the DOB is known.

**Change.** After the merge, recompute `member_age = age_on(member_dob, admission_date)` whenever `member_dob` or `admission_date` changed. Re-resolve the plan from the merged `plan_name`. Remove the matching `POLICY_CONTEXT_UNAVAILABLE:*` reasons once they are filled.

### P14: Never fabricate policy data

* Do not set or default `policy_start_date`, `end_date`, `member_dob` or `sum_insured` anywhere in runtime code.
* `scripts/seed_soap_mock_policies.py` must leave `StartDate` empty unless `--start-dates <file>` supplies real dates. That is the current behaviour; add a test so it stays that way.
* The UI shows the source of each policy value (card, core, or simulated core).

---

## Tests to add

| Test | Proves |
| :--- | :--- |
| `test_plan_citations_verbatim` | P1: every cited quote is in `clauses.json`; co-pay cites 6.1 and coverage cites 2.1; a missing section $\rightarrow$ `UNCITED_CLAUSE` and `payable=None` |
| `test_room_rate_days_missing_no_deduction` | P2: the ₹40,100 example pays ₹40,100 (stated rate used) or goes to query; never ₹11,100 |
| `test_room_rate_from_dates` | P2: no "x N" on the bill, admission 21st $\rightarrow$ discharge 27th gives 6 days |
| `test_mixed_icu_and_room` | P2: per-line limits applied |
| `test_sum_insured_cap` / `test_family_floater_balance` | P3 |
| `test_plan_for_name_partial_is_ambiguous` | P4: `"Starr"` $\rightarrow$ `None`; `"StarrSmartHealth"` $\rightarrow$ `smart` |
| `test_fracture_diagnosis_is_accident` | P5 |
| `test_clause_split_stops_at_next_section` | P6 |
| `test_same_day_discharge_review` | P7 |
| `test_mock_mode_populates_core_policies` | P8 |
| `test_sync_reevaluates_claims` / `test_evaluate_does_sync_lookup_when_uncached` | P9 |
| `test_sync_backoff_no_starvation` | P10: 25 failing numbers plus 1 good one; the good one is synced on the first pass |
| `test_missing_status_is_unknown` | P11 |
| `test_card_core_ocr_variants_not_mismatch` | P12: `StarrSmartHealth`/`Starr Smart Health`, `Rs 500,000`/`500000.00` |
| `test_core_dob_recomputes_age_and_copay` | P13: a senior with no card DOB gets the 20% co-pay once the core system supplies the DOB |
| `test_no_start_date_fabricated` | P14 |

All existing tests must still pass.

---

## Acceptance (60-claim sample pack, mock mode)

* 0 citations whose quote isn't word for word from the wording; every co-pay step cites §6.1.
* 0 claims where the room proportion was computed from a guessed daily rate.
* No payout above the sum insured.
* `core_policies` is filled for all 59 policy numbers in mock mode, with `simulated=1`.
* 0 false `CORE_POLICY_MISMATCH` on the sample pack.
* With no start dates available, the claims that are `query` **only** because of the waiting period carry the specific "policy start date not available from the core system" reason, and nothing else is fabricated to clear them.