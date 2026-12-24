# Evaluation harness

Runs the copilot against the contest's claims pack and scores the results. It uses only the public contract `POST /api/eval/claims` and the `status_url`, so the runtime code does not need to know the gold answers.

## 1. What you need

- The claims pack from the contest: 60 synthetic claims (scanned PDFs and phone photos) and 3 policy wordings, plus the 20-claim gold set.
- The copilot running with `EVAL_HOOK_ENABLED=true`.
- Python 3.12 with `httpx` and `pytest` installed.

## 2. Pack layout the harness expects

The harness reads one file, `manifest.json`, at the pack root. Each entry describes one claim and its gold answer.

```
pack/
  manifest.json
  claims/
    CLM-0001/
      bill_1.pdf
      discharge.jpg
    CLM-0002/
      ...
```

`manifest.json`:

```json
{
  "claims": [
    {
      "claim_id": "CLM-0001",
      "policy_number": "POL-A-1001",
      "files": ["claims/CLM-0001/bill_1.pdf", "claims/CLM-0001/discharge.jpg"],
      "tags": ["clean"],
      "expected": {
        "decision": "partial",
        "payable_amount": 42500.00,
        "fields": {
          "patient_name": "Ravi Kumar",
          "admission_date": "2026-01-03",
          "discharge_date": "2026-01-07",
          "diagnosis": "Dengue fever",
          "total_billed": 58000.00
        },
        "fraud_flags": []
      }
    }
  ]
}
```

Rules enforced by the loader:

- `decision` must be `approve`, `partial`, `reject`, or `query`.
- `payable_amount` is required for `approve`, `partial`, and `reject`, and must be `null` for `query`.
- `fields` may use only the five key fields. Omit a field if the gold set does not state it.
- `fraud_flags` may use only `duplicate_bill`, `impossible_dates`, `total_mismatch`, `name_age_mismatch`.
- Every file must exist inside the pack root.

`tags` are free-form labels such as `handwritten`, `duplicate`, `tampered`, `rotated`. They appear in the per-claim report so you can see which kinds of document cause failures.

### Converting the contest's gold set

The contest's gold set may be in a different format. Write a one-off conversion script that outputs `manifest.json` in the layout above. Do not edit the harness to read the original format. Keep the converter in `eval/tools/` and commit it so the conversion is repeatable.

## 3. Run it

Smoke test on 3 claims first:

```bash
python -m eval.run_eval --pack ./pack --api http://localhost:8000 \
  --files-base-url http://host.docker.internal:8765 --limit 3
```

Full run:

```bash
python -m eval.run_eval --pack ./pack --api http://localhost:8000 \
  --files-base-url http://host.docker.internal:8765 \
  --policy-version "policies v1" --out eval/reports
```

Notes:

- `--files-base-url` must be reachable from the API container. On Docker Desktop, use `host.docker.internal`. On Linux, use the host's bridge IP or run the pack server as a Compose service.
- The harness serves the pack on port 8765 unless `--no-serve` is passed. Use `--no-serve` if the files are already hosted elsewhere.
- Run the tests first: `pytest eval/tests`.

## 4. Reading the report

Each run writes `eval/reports/eval_<UTC timestamp>.json`. The main sections:

| Section | What it tells you |
|---|---|
| `decisions.accuracy` | Share of claims with the exact expected decision |
| `decisions.confusion_expected_by_predicted` | Where wrong decisions go, for example `approve` predicted as `query` |
| `field_scores` | Precision, recall, and F1 per key field |
| `field_f1_mean` | Average F1 across the five key fields |
| `payable` | Median and P90 percentage error, and share of claims within 2% |
| `flags` | Precision, recall, and counts per fraud flag type |
| `claims_not_ready` | Claims that failed or timed out. Investigate these first |
| `latency` | Median and P90 wall time per claim |
| `per_claim` | Expected and predicted values side by side, with tags |
| `meta` | Commit, policy label, and time of the run |

Reports are the evidence for pilot decisions. Keep them with the commit they came from.

## 5. Scoring rules

- **Fields.** A value counts as correct after normalisation: case-insensitive text with titles removed, dates converted to ISO format, money compared to the paisa. A wrong value counts as both a false positive and a false negative. A missing value where the gold set has one counts as a false negative.
- **Payable.** Percentage error is `|predicted − expected| / expected × 100`. If the gold amount is zero, the error is 0 for a zero prediction and 100 otherwise. A missing prediction is excluded from error statistics and counted in `missing`, so check that count.
- **Decision.** Exact match on the four values.
- **Flags.** Each flag type is scored per claim as present or absent, so a claim with two duplicate flags counts once.

## 6. Keeping the evaluation honest

- The harness never reads the copilot's source code, and the copilot never imports from `eval/`. Keep it that way. A test in `eval/tests` checks the import direction; add a similar check in the main test suite (`grep -r "eval" src/` must return nothing relevant).
- Do not tune rules, thresholds, or templates for a specific gold claim by its ID. If a fix only helps one claim, it is overfitting. Prefer fixes that help a whole tag group.
- Keep a separate hold-out. If the contest provides 60 claims but only 20 have gold answers, use the 20 for tuning and report the 40 unlabelled claims only as run-time health checks (`claims_not_ready`, latency, cost). Do not invent answers for them.
- Record the policy version label and commit on every run. A score without these cannot be compared with a later one.

## 7. Known limits

- Scores depend on the gold set being correct. If you find a gold answer that conflicts with the policy wording, report it to the contest organisers rather than changing the answer silently.
- Twenty claims is a small sample. A difference of a few percentage points between two runs is noise. Compare runs on the per-tag breakdown before drawing conclusions.
- The harness measures the eval hook's view of the pipeline. Officer overrides and core-system reconciliation are outside this evaluation.
