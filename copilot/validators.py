from __future__ import annotations

from datetime import date
from typing import Any


def run_validators(details: dict[str, Any], pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Record deterministic extraction checks and the pages they depend on."""
    results: list[dict[str, Any]] = []
    bills = details.get("bills") or []
    for bill in bills:
        total, line_sum = bill.get("stated_total"), bill.get("line_sum")
        if total is None:
            continue
        try:
            ok = abs(float(total) - float(line_sum)) <= 1.0
        except (TypeError, ValueError):
            ok = False
        results.append({"check": "bill_reconciles", "status": "passed" if ok else "failed",
                        "attempts": [], "final": "reconciled" if ok else "TOTAL_MISMATCH",
                        "pages": [bill.get("page")]})
    fields = details.get("fields") or {}
    for key in ("admission_date", "discharge_date"):
        raw = fields.get(key, {}).get("value")
        if raw is None:
            continue
        try:
            parsed = date.fromisoformat(str(raw))
            valid = parsed <= date.today()
        except ValueError:
            valid = False
        results.append({"check": "dates_valid", "status": "passed" if valid else "failed",
                        "attempts": [], "final": "valid" if valid else f"EXTRACTION_UNCERTAIN:date:{key}",
                        "pages": [source.get("page") for source in pages
                                  if source.get("page_type") in {"discharge", "prescription"}]})
    required = ("patient_name", "admission_date", "discharge_date", "diagnosis")
    for key in required:
        if not fields.get(key, {}).get("value"):
            results.append({"check": "required_fields", "status": "failed", "attempts": [],
                            "final": f"EXTRACTION_UNCERTAIN:missing:{key}", "pages": []})
    details["validation"] = results
    return results
