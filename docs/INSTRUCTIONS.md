# ClaimLens: OCR pipeline enhancement (change specification for the coding agent)

**Repo:** `RK-YADAV/Starr_ClaimLens`, based on `origin/main` @ `8368d65`. **Goal:** make OCR -> extraction -> decision accurate on the sample pack. Do this by fixing how OCR tokens are ordered, paired and parsed. Escalate on failed internal checks instead of on confidence. Keep the quality data instead of throwing it away.

**Out of scope (do not touch):**
* LLM / gateway / vision-client wiring;
* plan rules and amounts;
* the SOAP adapter;
* the UI, apart from the page-quality counter's data source.

Keep the document stack at **pypdfium2 + RapidOCR**. Do not add PyMuPDF.

Make the changes in the order below; each one builds on the previous. Every change lists **Files**, **Change**, and **Done when** (the test that proves it).

---

## C1: Reading order: one text line per row, left to right

**Files:** `copilot/ocr.py`

**Why:** tokens are sorted by `(center_y, center_x)`. On a tilted scan, a value that sits slightly higher than its label comes first (`Geeta Menon | Member:`).

**Change**
1. In `_deskew_and_group_rows`, after the row loop, re-sort and renumber:
```python
tokens.sort(key=lambda t: (t["row"], t["center"][0]))
for idx, t in enumerate(tokens, start=1):
    t["line"] = idx
```

2. Add a helper and use it wherever page text is built from RapidOCR lines. That is `_ocr_pdf` and `_ocr_image`, which today do `"\n".join(line["text"] for line in rapid_lines)`.
```python
def _rows_to_text(tokens: list[dict[str, Any]], gap: float = 0.08) -> str:
    out, row, prev = [], None, None
    for t in tokens:  # already sorted by (row, x)
        if t["row"] != row:
            out.append(t["text"]); row = t["row"]
        else:
            sep = " | " if prev and t["bbox"][0] - prev["bbox"][2] > gap else " "
            out[-1] += sep + t["text"]
        prev = t
    return "\n".join(out)
```

3. In `structured._extract_label_values`, **delete** the "value sits on the line above a bare label" fallback (the `re.fullmatch(... label \s*:)` / `lines[i - 1]` branch). It is no longer needed, and it is what shifted values onto the wrong label.

**Done when:** a fixture of real policy-card tokens (where the value's `cy` is 0.003 above the label's) yields text lines `Member: Geeta Menon` and `Policy No: STH2400074`, and `extract_claim(...)` gives `card_policy_number == "STH2400074"` and `plan_name == "Starr Smart Health"`.

---

## C2: One shared builder for extraction documents (worker, re-evaluate, upload)

**Files:** `copilot/pipeline.py` (new helper), `copilot/worker.py`, `copilot/main.py` (re-evaluate around line 365, upload around line 761)

**Why:**
* re-evaluate and upload build `documents` without `page_provenance`, so the structured extractor gets no token geometry and silently falls back to text-only bill parsing;
* upload stores `ocr_doc.full_text` (plain text) while the other paths store JSON;
* the three paths produce different results for the same file.

**Change**
1. Add to `pipeline.py`:
```python
def ocr_storage_json(ocr_doc: OcrDocumentResult) -> str:
    return json.dumps({"engine": ocr_doc.engine, "pages": [
        {"page": p.page, "text": p.text, "method": p.method, "confidence": p.confidence,
         "quality_score": p.quality_score, "quality_band": p.quality_band, "dpi": p.dpi,
         "line_provenance": p.line_provenance} for p in ocr_doc.pages]}, ensure_ascii=False)

def extraction_document(row: dict, pages: list[dict], classification: str) -> dict:
    return {"file_id": row["file_id"], "filename": row["filename"], "sha256": row["sha256"],
            "classification": classification,
            "pages": [(p["page"], p["text"]) for p in pages],
            "page_provenance": [p.get("line_provenance", []) for p in pages],
            "page_quality": [{"page": p["page"], "score": p.get("quality_score"),
                              "band": p.get("quality_band", "unscored"), "method": p.get("method")}
                             for p in pages],
            "page_count": max(1, len(pages)), "object_path": row.get("object_path")}
```

2. The worker, re-evaluate and upload all store `ocr_storage_json(...)` in `stored_files.text_content` and build documents with `extraction_document(...)`. `worker._read_stored_file` reads the new keys and treats missing ones as unscored.
3. Add a one-off migration in `database.init` (or a script): any `stored_files.text_content` that is not JSON is re-OCR'd on the next evaluation rather than parsed as text.

**Done when:** for the same file, the worker, re-evaluate and upload produce identical `details["lines"]` and `details["fields"]` (a parametrised test over all three entry points).

---

## C3: Pair bill amounts with descriptions by deskewed row

**Files:** `copilot/structured.py::parse_geometric_bill_rows`

**Why:** pairing uses the raw (skewed) bbox, accepting an amount and description whose centres are within 0.015 of each other. On tilted scans every amount pairs with the line *above* it. In CLM005, room rent was read as ₹2,400 instead of ₹32,400, and the first line was dropped.

**Change**
1. Match on the deskewed row, and fall back to the y-distance rule only when a row is missing:
```python
and (token.row == amount_token.row if token.row and amount_token.row
     else abs(amount_y - (bbox[1] + bbox[3]) / 2) <= 0.015)
```

2. Limit the table to rows strictly between the header row (a token matching `particulars|description` plus a token matching `amount`) and the first `TOTAL` row. Ignore amount-like tokens outside it (GSTIN, dates, IP numbers).
3. If a description row inside the table has no parseable amount, **do not drop it**. Append a `BillLine` with `amount=None`, `review_required=True`, and the quality signal `amount_unreadable:<description>`. Update `line_sum` and the downstream code to skip `None` amounts, and record `unreadable_lines` on the bill.

**Done when:**
* the CLM005 bill fixture gives 8 lines, `Room rent == 32400.00`, and `line_sum == stated_total == 53200.00`;
* a fixture with one unreadable amount keeps that line with `amount=None`.

---

## C4: Label parsing

**Files:** `copilot/structured.py` (`_KNOWN_LABELS`, `_GLUED_LABEL_RE`, `_normalise_line`, `_extract_label_values`, `extract_claim`)

**Why:**
* a value ends at *any* `Word:`, so `Patient: Geeta Menon Collected:` gives `Geeta`;
* labels with missing spaces (`Date ofadmission`) and accented characters (`discharge`) don't match;
* bill labels `Admitted:`, `Discharged:` and `Age / Sex:`, and the discharge/prescription label `Name:`, are not read at all.

**Change**
```python
import unicodedata
_KNOWN_LABELS += ("Admitted", "Discharged", "Age / Sex", "Name", "IP No", "Treating doctor")

def _label_pattern(label: str) -> str:  # tolerate dropped spaces
    return r"\s*".join(re.escape(w) for w in label.split())

_LABEL_ALT = "|".join(_label_pattern(l) for l in sorted(_KNOWN_LABELS, key=len, reverse=True))

def _fold(text: str) -> str:  # strip OCR accents
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
```

* `_GLUED_LABEL_RE` uses `_LABEL_ALT`.
* `_normalise_line` starts with `_fold(line)`.
* The value regex in `_extract_label_values` stops only at a known label:
```python
r"\b" + _label_pattern(label) + r"\s*:\s*([^|]+?)(?=\s*\b(?:" + _LABEL_ALT + r")\s*:|$)"
```
* Match labels longest-first, so that `Name` does not capture inside `Patient Name` / `Member Name`. Keep the first value per key.
* In `extract_claim`:
  * admission falls back to `kv["admitted"]`, and discharge to `kv["discharged"]`;
  * names come from `patient_name | patient | member_name | member | name`;
  * ages come from `age` and `age_/_sex` (take the leading integer).

**Done when:**
* `_extract_label_values("Patient: Geeta Menon Collected: 2026-11-21") == {"patient": "Geeta Menon", "collected": "2026-11-21"}`;
* `"Date ofadmission: 2026-11-21"` -> `date_of_admission`;
* `"Date of discharge: 2026-11-27"` -> `date_of_discharge`;
* a bill with only `Admitted:/Discharged:` fills both dates.

---

## C5: Single page classifier, word-boundary and space-tolerant

**Files:** `copilot/structured.py::classify_page`, `copilot/pipeline.py::classify`

**Why:**
* the two classifiers disagree: every policy card and lab report is stored as `other`;
* substring tests like `"bd" in low` match `"abdominal"`;
* `DISCHARGESUMMARY` with the space dropped is missed.

**Change**
* Keep one classifier (`structured.classify_page`), returning `bill | discharge | policy_card | lab_report | prescription | other`.
* Use regexes with `\b` and `\s*` between words (for example `discharge\s*summary`, `\brx\b`, `\b(?:bd|tds|od)\b`, `final\s*bill|invoice`, `policy\s*no.*sum\s*insured`).
* Have `pipeline.classify` call it, so the stored `classification` matches what extraction used.
* Score multiple signals instead of taking the first match. A bill needs at least 2 of: bill number, `particulars`/`amount` header, `total`, at least 3 amount tokens in the right column.

**Done when:** on the sample pack, every policy card -> `policy_card`, every discharge summary -> `discharge`, and every lab report -> `lab_report`. Add a test with one fixture per type, plus a discharge summary that mentions "abdominal pain" (it must not become `prescription`).

---

## C6: Name and age cross-check across all documents, with OCR tolerance

**Files:** `copilot/structured.py::extract_claim` (`cross_findings`), `copilot/evaluate.py` (flag building)

**Why:**
* the check never reads the discharge summary or prescription, and never reads the bill's age;
* the real traps CLM023 (discharge "Rekha Rao", age 37 vs 51) and CLM049 (discharge "Ramesh Joshi", age 47 vs 61) are missed;
* handwriting variants such as "Chavhan"/"Chauhan" must not raise a fraud flag.

**Change**
* Collect `(doc_type, file_id, page, name)` and `(doc_type, file_id, page, age)` from every page.
* Fold names with `_fold`, lowercase them, and apply the OCR confusion map (`rn->m`, `0->o`, `1->l`, `i->l`). Split into tokens: glued names (`DineshNaidu`) are compared without spaces.
* Compare each name with the policy-card name:
  * same surname, and first names within Levenshtein distance 1 -> same person;
  * surname distance >= 3 (or a completely different surname token) -> `name_age_mismatch`, severity `review`;
  * otherwise -> `name_spelling_variance`, severity `quality`. This is not in `EVAL_FLAGS`.
* Ages: compute `dob_age = age_on(member_dob, admission_date)`. Any stated age differing from `dob_age`, or from another stated age, by more than 1 -> `name_age_mismatch`.
* `compared_values` lists each document's value with its type and file, so the officer sees which document disagrees.

**Done when:**
* CLM023 and CLM049 fixtures raise `name_age_mismatch` naming the discharge summary;
* CLM009 ("Chavhan") and CLM039 ("Calitha") raise only `name_spelling_variance`;
* a claim with "DineshNaidu" vs "Dinesh Naidu" raises nothing.

---

## C7: RapidOCR orientation: stop 180° flips of single lines

**Files:** `copilot/ocr.py` (`_get_local_ocr_engine`, `_run_local_ocr_on_bytes`, `_ocr_pdf`, `_ocr_image`)

**Why:** RapidOCR's per-line direction classifier flipped one amount crop on CLM033 (`9,000.00 -> 00.000'6`), and that bill line was lost.

**Change**
1. Create the engine with the line classifier off. The key in the installed rapidocr 3.x is `Global.use_cls`:
```python
_local_ocr_engine = RapidOCR(params={"Global.use_cls": False})
```

2. Detect orientation once per page instead. OCR the page as rendered. If fewer than 3 tokens come back, or more than 30% of amount-column tokens fail `parse_money`, rotate the image 180° (and 90°/270° for photos whose width is greater than their height), OCR again, and keep the best result: most parseable tokens first, then mean confidence. Record `orientation` on `OcrPageResult`.
3. Backstop: if an amount-column token fails `parse_money` but `parse_money(token[::-1].replace("'", ","))` succeeds, re-OCR that crop (bbox plus 4 px padding, at 300 DPI) and use the re-read only if it parses. Never take the reversed string as the value.

**Done when:** the CLM033 bill gives 12 lines including `Anaesthetist fees 9000.00`, and `line_sum == 126800.00`. A test with a page rotated 180° gives the same lines as the upright page.

---

## C8: Escalate on failed internal checks, not on confidence

**Files:** new `copilot/validators.py`; `copilot/structured.py`; `copilot/evaluate.py`; `copilot/ocr.py` (crop re-OCR helper)

**Why:**
* RapidOCR mean confidence is >= 0.95 on every sample page, so the weak-page rule never fires and the vision tier never runs;
* the `< 0.9` line threshold yields zero signals;
* real errors (a flipped amount, the handwritten date `2026-10-74`, swapped pairings) are only caught by checking the extracted values against each other.

**Change.** Add `run_validators(details, pages) -> list[ValidatorResult]`. Run it after `extract_claim` and before adjudication. Each check that fails triggers the escalation in its row, scoped to the affected page or crop only:

| Validator | Check | On failure (in this order) |
| :--- | :--- | :--- |
| `bill_reconciles` | `abs(stated_total - line_sum) <= 1.00` | (a) Re-pair by order: sort descriptions and amounts top to bottom inside the table and pair them one-to-one. If that reconciles, keep it and add `repaired:alignment`. (b) Re-OCR the amount column at 300 DPI. (c) Use the vision tier for that page if configured. (d) Otherwise raise `TOTAL_MISMATCH`. |
| `room_rate_consistent` | The room line equals the stated `@ Rs X/day x N` on the bill | Re-OCR the room line. If still inconsistent -> `EXTRACTION_UNCERTAIN:room_rate`. Also set `room_rate_per_day` from the stated `X` when present (not `amount / days`). |
| `dates_valid` | Every date parses and falls between DOB and today | Re-OCR the crop. Otherwise set the field to `None` with `review_required=True` and add `EXTRACTION_UNCERTAIN:date:<field>`. An invalid date never goes into `IMPOSSIBLE_DATES`. |
| `required_fields` | Name, admission, discharge, diagnosis, at least one bill with a TOTAL | Escalate the page most likely to hold the missing field (by page type), then add `EXTRACTION_UNCERTAIN:missing:<field>`. |
| `policy_number_match` | The card policy number equals the claim's, after folding `O->0`, `I->1`, `S->5` | Re-OCR the crop before raising `POLICY_NUMBER_MISMATCH`. |

* Add `copilot/ocr.py::reocr_crop(path, page, bbox, dpi=300) -> list[token]`, which renders only that region with pypdfium2 (or crops the image) and runs RapidOCR.
* Keep **document inconsistencies** (`TOTAL_MISMATCH`, `IMPOSSIBLE_DATES`, `name_age_mismatch`, `DUPLICATE_BILL`, `altered_copy`) separate from **extraction uncertainty** (`EXTRACTION_UNCERTAIN:*`, severity `quality`). Only the first group goes in `fraud_flags`.
* `EXTRACTION_UNCERTAIN:*` reason codes route the claim to `query` with officer review of the named pages.
* Rename the flag `possible_tampering` (today fed by low-confidence lines) to `extraction_quality`, severity `quality`.
* Store every validator result in `details["validation"]` (`check`, `status`, `attempts[]`, `final`, `pages`) so the UI and audit can show what was retried.

**Done when:**
* CLM005-style misalignment is repaired without `TOTAL_MISMATCH`;
* CLM008 and CLM041 (TOTAL inflated by ₹40,000 / ₹22,000 over correctly read lines) still raise `TOTAL_MISMATCH`;
* CLM016's prescription date `2026-10-74` becomes `EXTRACTION_UNCERTAIN:date`;
* CLM016's real admission-after-discharge still raises `IMPOSSIBLE_DATES`.

---

## C9: Keep OCR text and real page quality

**Files:** `copilot/ocr.py` (`_ocr_pdf`, `_ocr_image`), `copilot/worker.py`, `copilot/main.py` (re-evaluate; page-quality counter source)

**Why:**
* a weak page with no vision tier is stored with empty text (`method="tier2_unavailable"`), which throws away RapidOCR's partial read;
* `worker.process_claim` hardcodes `page_quality` to `band="unscored"` for every page, so the UI's low-quality page counter is always 0.

**Change**
1. Weak page with no vision tier: keep RapidOCR's text and `line_provenance`, and set `method="local_rapidocr_weak"` and `quality_band="low"`. Use `tier2_unavailable` only when RapidOCR itself returned nothing.
2. Build `details["page_quality"]` from the stored page fields (C2), not hardcoded. Set `band` to:
   * `low` if the page is weak, or a validator failed on it after all retries;
   * `review` if the page was repaired or escalated;
   * otherwise `good`.
   Set `handling` to `auto`, `repaired`, `vision` or `officer_review`.
3. The UI counter at `main.py:923` then works unchanged.

**Done when:** a test forcing a weak page with no vision extractor still produces text with band `low`. The worker test asserts that `page_quality` bands come from OCR and validators, not a constant.

---

## C10: Duplicate bill copies: compare content

**Files:** `copilot/structured.py::extract_claim` (dedupe block), `copilot/evaluate.py`, `copilot/models.py` (`EVAL_FLAGS` unchanged: new flag outside it, or confirm with the owner)

**Why:** the second copy of a bill is skipped on bill number alone, so a re-scan with altered amounts would never be compared.

**Change.** When the bill key repeats, parse both copies and compare `(description, amount)` multisets and `stated_total`:
* identical -> keep the current `duplicate_bill` / `DUPLICATE_BILL` and use one copy;
* different -> `altered_copy`, severity `review`, reason `ALTERED_BILL_COPY`. Keep both versions in `details["bills"]` with a field-level diff, and use the **lower** total for adjudication until an officer resolves it.

**Done when:** the 12 sample re-scan pairs (CLM007, 019, 024, 026, 032, 033, 036, 040, 043, 044, 048, 059) raise `duplicate_bill` only, and a fixture with one amount changed on the second copy raises `altered_copy`.

---

## Tests to add

Use real token fixtures under `tests/fixtures/ocr/`: trimmed `line_provenance` JSON taken from the sample pack. One test file per change:
* `test_ocr_reading_order.py` (C1)
* `test_document_builder_parity.py` (C2)
* `test_bill_rows_skew.py` (C3)
* `test_label_parsing.py` (C4)
* `test_page_classifier.py` (C5)
* `test_name_age_crosscheck.py` (C6)
* `test_ocr_orientation.py` (C7, with RapidOCR mocked to return a reversed token)
* `test_validators.py` (C8)
* `test_page_quality_persisted.py` (C9)
* `test_duplicate_vs_altered_copy.py` (C10)

All existing tests (113 on `8368d65`) must still pass.

---

## Benchmark and acceptance

Add `scripts/ocr_benchmark.py`, based on `claims_processor/ocr_bench/score_pack.py`. It OCRs the pack once (cached per file hash), runs extraction, validators and adjudication with `load_core_policy=False` and `record_fingerprints=False`, and prints the metrics below. It must not read `gold_set_20.json`.

Acceptance on the 60-claim sample pack:

| Metric | Required |
| :--- | :--- |
| patient name, admission, discharge, diagnosis, DOB, plan, card policy no. | 60 / 60 filled |
| Bills reconciled (after repair) | 58 / 60. The two that don't reconcile must be CLM008 and CLM041. |
| `TOTAL_MISMATCH` | CLM008, CLM041 only |
| `name_age_mismatch` | CLM023, CLM049 only |
| `POLICY_NUMBER_MISMATCH` | none |
| `IMPOSSIBLE_DATES` | CLM016 only |
| `duplicate_bill` | the 12 re-scan claims listed in C10; no `altered_copy` |
| `page_quality` | real bands; non-`good` only on pages a validator touched |

---

## Guardrails

* Never fabricate policy start dates, DOBs or plan data. Claims missing the policy start date stay `query` (`POLICY_CONTEXT_UNAVAILABLE:waiting_period`) until the core policy lookup supplies it.
* Send the vision tier one page or crop at a time, and only after a check has failed. Never send a whole claim.
* No PyMuPDF.
* Do not change the `POST /api/eval/claims` contract.

**Reference:** a partial implementation of C3 and C4 (and the measurements behind this spec) is in `claims_processor/ocr_bench/experimental_structured_fixes.patch` and `CLAIMLENS_OCR_ACCURACY_PROMPT.md`.
