from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


FIELD_NAMES = (
    "patient_name",
    "admission_date",
    "discharge_date",
    "diagnosis",
    "total_billed",
)
EVAL_FLAGS = {
    "duplicate_bill",
    "impossible_dates",
    "total_mismatch",
    "name_age_mismatch",
}


@dataclass
class Evidence:
    file_id: str | None
    page: int | None
    excerpt: str | None = None
    bbox: list[float] | None = None


@dataclass
class FieldValue:
    value: Any
    provenance: str
    confidence: float | None
    source: Evidence | None
    review_required: bool = False


@dataclass
class BillLine:
    description: str
    amount: Decimal
    category: str = "unclassified"
    evidence: Evidence | None = None
    confidence: float | None = None
    review_required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise TypeError("bill line amount must be a finite Decimal")
        if self.amount < 0:
            raise ValueError("bill line amount cannot be negative")


@dataclass
class ClaimFacts:
    fields: dict[str, FieldValue]
    lines: list[BillLine] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)
    evidence_conflicts: list[str] = field(default_factory=list)
    file_hashes: list[str] = field(default_factory=list)
    policy_context: dict[str, Any] = field(default_factory=dict)


@dataclass
class CalculationStep:
    rule_id: str
    line_description: str
    inputs: dict[str, Any]
    output: Decimal
    clause_ref: dict[str, Any] | None


@dataclass
class Decision:
    decision: str
    payable_amount: Decimal | None
    reason_codes: list[str]
    calculation_steps: list[CalculationStep]
    policy_version: str | None = None
    policy_hash: str | None = None
