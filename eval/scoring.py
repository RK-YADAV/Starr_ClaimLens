from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any, Iterable

from eval.gold_pack import GOLD_FIELDS, GoldClaim


@dataclass
class FieldCounts:
    tp: int = 0
    fp: int = 0
    fn: int = 0

    def as_dict(self) -> dict[str, int | float]:
        precision = self.tp / (self.tp + self.fp) if self.tp + self.fp else 0.0
        recall = self.tp / (self.tp + self.fn) if self.tp + self.fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        return {
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
        }


def _normalise(field: str, value: Any) -> Any:
    if value is None or value == "":
        return None
    if field in {"admission_date", "discharge_date"}:
        for fmt in (
            "%Y-%m-%d",
            "%d/%m/%Y",
            "%d-%m-%Y",
            "%d-%b-%Y",
            "%d %b %Y",
            "%d %B %Y",
        ):
            try:
                return datetime.strptime(str(value).strip(), fmt).date().isoformat()
            except ValueError:
                continue
        return str(value).strip()
    if field == "total_billed":
        cleaned = re.sub(r"[,\s₹]|INR|Rs\.?", "", str(value), flags=re.IGNORECASE)
        try:
            return Decimal(cleaned).quantize(Decimal("0.01"))
        except InvalidOperation:
            return None
    text = re.sub(r"\s+", " ", str(value)).strip().casefold()
    text = re.sub(r"^(mr|mrs|ms|dr)\.?\s+", "", text)
    return text or None


def score_fields(
    claims: Iterable[GoldClaim], predictions: dict[str, dict[str, Any]]
) -> dict[str, dict[str, int | float]]:
    scores = {field: FieldCounts() for field in GOLD_FIELDS}
    for claim in claims:
        prediction = predictions.get(claim.claim_id, {}).get("fields") or {}
        for field in GOLD_FIELDS:
            expected = _normalise(field, claim.fields.get(field))
            predicted = _normalise(field, prediction.get(field))
            count = scores[field]
            if expected is not None and predicted is not None:
                if expected == predicted:
                    count.tp += 1
                else:
                    count.fp += 1
                    count.fn += 1
            elif expected is not None:
                count.fn += 1
            elif predicted is not None:
                count.fp += 1
    return {field: count.as_dict() for field, count in scores.items()}


def _money(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount.quantize(Decimal("0.01")) if amount.is_finite() else None


def payable_metrics(
    claims: Iterable[GoldClaim], predictions: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    per_claim: list[dict[str, Any]] = []
    pct_values: list[Decimal] = []
    for claim in claims:
        predicted = _money(predictions.get(claim.claim_id, {}).get("payable_amount"))
        expected = (
            claim.payable_amount.quantize(Decimal("0.01"))
            if claim.payable_amount is not None
            else None
        )
        abs_error = abs(predicted - expected) if predicted is not None and expected is not None else None
        pct_error = (
            (abs_error / expected * Decimal("100"))
            if abs_error is not None and expected is not None and expected != 0
            else (
                Decimal("0") if abs_error == 0
                else Decimal("100") if abs_error is not None and expected == 0
                else None
            )
        )
        if pct_error is not None:
            pct_values.append(pct_error)
        per_claim.append({
            "claim_id": claim.claim_id,
            "expected": format(expected, "f") if expected is not None else None,
            "predicted": format(predicted, "f") if predicted is not None else None,
            "absolute_error": format(abs_error, "f") if abs_error is not None else None,
            "percentage_error": format(pct_error.quantize(Decimal("0.0001")), "f")
            if pct_error is not None else None,
        })
    sorted_pct = sorted(pct_values)
    def percentile(q: Decimal) -> Decimal | None:
        if not sorted_pct:
            return None
        index = int((q * Decimal(len(sorted_pct) - 1)).quantize(Decimal("1")))
        return sorted_pct[index]
    return {
        "per_claim": per_claim,
        "scored": len(pct_values),
        "missing": len(per_claim) - len(pct_values),
        "median_percentage_error": (
            format(median(pct_values).quantize(Decimal("0.0001")), "f")
            if pct_values else None
        ),
        "p90_percentage_error": (
            format(percentile(Decimal("0.9")).quantize(Decimal("0.0001")), "f")
            if pct_values else None
        ),
        "share_within_2_percent": (
            round(sum(value <= Decimal("2") for value in pct_values) / len(pct_values), 4)
            if pct_values else None
        ),
    }


def decision_metrics(
    claims: Iterable[GoldClaim], predictions: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    decisions = ("approve", "partial", "reject", "query")
    confusion = {
        expected: {predicted: 0 for predicted in (*decisions, "unavailable")}
        for expected in decisions
    }
    correct = 0
    scored = 0
    unavailable = 0
    for claim in claims:
        predicted = predictions.get(claim.claim_id, {}).get("decision")
        if predicted not in decisions:
            predicted = "unavailable"
            unavailable += 1
        else:
            if predicted == claim.decision:
                correct += 1
        scored += 1
        confusion[claim.decision][predicted] += 1
    return {
        "scored": scored,
        "correct": correct,
        "unavailable": unavailable,
        "accuracy": round(correct / scored, 4) if scored else None,
        "confusion_expected_by_predicted": confusion,
    }


def fraud_metrics(
    claims: Iterable[GoldClaim], predictions: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    supported = [claim for claim in claims if claim.expected_flags is not None]
    if not supported:
        return {
            "available": False,
            "reason": "gold_set_has_no_fraud_flags",
            "scored_claims": 0,
            "by_flag": {},
        }
    all_flags = sorted({flag for claim in supported for flag in claim.expected_flags or ()})
    all_flags = sorted(
        set(all_flags)
        | {
            flag
            for claim in supported
            for flag in predictions.get(claim.claim_id, {}).get("fraud_flags", [])
        }
    )
    by_flag: dict[str, dict[str, int | float]] = {}
    for flag in all_flags:
        tp = fp = fn = 0
        for claim in supported:
            actual = flag in (claim.expected_flags or ())
            predicted = flag in predictions.get(claim.claim_id, {}).get("fraud_flags", [])
            if predicted and actual:
                tp += 1
            elif predicted:
                fp += 1
            elif actual:
                fn += 1
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        by_flag[flag] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
        }
    return {"available": True, "scored_claims": len(supported), "by_flag": by_flag}
