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
    line: int | None = None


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
    amount: Decimal | None
    category: str = "unclassified"
    evidence: Evidence | None = None
    confidence: float | None = None
    review_required: bool = True

    def __post_init__(self) -> None:
        if self.amount is None:
            return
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


@dataclass(frozen=True)
class AdjudicationPayload:
    decision: str | None
    payable_amount: Decimal | None
    deduction_breakdown: tuple[tuple[str, str, str], ...]
    reason_codes: tuple[str, ...]
    fraud_flags: tuple[str, ...]
    citations: tuple[tuple[str | None, int | None, str | None, str], ...]

    def __post_init__(self) -> None:
        if self.payable_amount is not None and (
            not isinstance(self.payable_amount, Decimal)
            or not self.payable_amount.is_finite()
        ):
            raise TypeError("adjudication payable amount must be a finite Decimal")
        if not all(
            isinstance(value, tuple)
            for value in (
                self.deduction_breakdown,
                self.reason_codes,
                self.fraud_flags,
                self.citations,
            )
        ):
            raise TypeError("adjudication payload collections must be immutable tuples")
        if any(not isinstance(item, tuple) for item in self.deduction_breakdown):
            raise TypeError("deduction entries must be immutable tuples")
        if any(not isinstance(item, tuple) for item in self.citations):
            raise TypeError("citation entries must be immutable tuples")

    @classmethod
    def from_decision(
        cls,
        decision: Decision | None,
        *,
        fraud_flags: list[str] | tuple[str, ...] = (),
        citations: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    ) -> AdjudicationPayload:
        deduction_sources = {
            "exclusion": "billed",
            "room_rent_proportion": "billed",
            "sub_limit": "before_cap",
            "waiting_period": "before_waiting",
            "copay": "allowed",
        }
        deductions: list[tuple[str, str, str]] = []
        if decision:
            for step in decision.calculation_steps:
                input_name = deduction_sources.get(step.rule_id)
                before = step.inputs.get(input_name) if input_name else None
                if isinstance(before, Decimal):
                    deductions.append(
                        (
                            step.rule_id,
                            step.line_description,
                            str((before - step.output).quantize(Decimal("0.01"))),
                        )
                    )

        citation_entries = []
        for citation in citations:
            if not isinstance(citation, dict):
                raise TypeError("adjudication citations must be objects")
            document = citation.get("document")
            page = citation.get("page", citation.get("page_number"))
            section = citation.get("section", citation.get("section_id"))
            quote = citation.get("quote", citation.get("raw_text", ""))
            if page is not None and not isinstance(page, int):
                raise TypeError("citation page must be an integer")
            if any(value is not None and not isinstance(value, str) for value in (document, section, quote)):
                raise TypeError("citation text metadata must be strings")
            citation_entries.append((document, page, section, quote))

        return cls(
            decision=decision.decision if decision else None,
            payable_amount=decision.payable_amount if decision else None,
            deduction_breakdown=tuple(deductions),
            reason_codes=tuple(decision.reason_codes) if decision else (),
            fraud_flags=tuple(fraud_flags),
            citations=tuple(dict.fromkeys(citation_entries)),
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AdjudicationPayload:
        if not isinstance(raw, dict):
            raise TypeError("adjudication payload must be an object")
        decision = raw.get("decision")
        if decision is not None and decision not in {"approve", "partial", "reject", "query"}:
            raise ValueError("adjudication decision is invalid")
        payable_raw = raw.get("payable_amount")
        payable = Decimal(str(payable_raw)) if payable_raw is not None else None
        deductions = raw.get("deduction_breakdown")
        reason_codes = raw.get("reason_codes")
        fraud_flags = raw.get("fraud_flags")
        citations = raw.get("citations")
        if not isinstance(deductions, list) or not isinstance(reason_codes, list):
            raise TypeError("adjudication payload collections are invalid")
        if not isinstance(fraud_flags, list) or not isinstance(citations, list):
            raise TypeError("adjudication payload collections are invalid")
        if any(not isinstance(value, str) for value in (*reason_codes, *fraud_flags)):
            raise TypeError("adjudication codes must be strings")
        deduction_rows = []
        for item in deductions:
            if not isinstance(item, dict) or any(
                not isinstance(item.get(key), str)
                for key in ("rule_id", "description", "amount")
            ):
                raise TypeError("adjudication deduction entry is invalid")
            deduction_rows.append(
                (item["rule_id"], item["description"], item["amount"])
            )
        citation_rows = []
        for item in citations:
            if not isinstance(item, dict):
                raise TypeError("adjudication citation entry is invalid")
            document = item.get("document")
            page = item.get("page_number")
            section = item.get("section_id")
            text = item.get("raw_text", "")
            if page is not None and not isinstance(page, int):
                raise TypeError("adjudication citation page is invalid")
            if any(
                value is not None and not isinstance(value, str)
                for value in (document, section)
            ) or not isinstance(text, str):
                raise TypeError("adjudication citation text is invalid")
            citation_rows.append((document, page, section, text))
        return cls(
            decision=decision,
            payable_amount=payable,
            deduction_breakdown=tuple(deduction_rows),
            reason_codes=tuple(reason_codes),
            fraud_flags=tuple(fraud_flags),
            citations=tuple(citation_rows),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "payable_amount": (
                str(self.payable_amount) if self.payable_amount is not None else None
            ),
            "deduction_breakdown": [
                {"rule_id": rule_id, "description": description, "amount": amount}
                for rule_id, description, amount in self.deduction_breakdown
            ],
            "reason_codes": list(self.reason_codes),
            "fraud_flags": list(self.fraud_flags),
            "citations": [
                {
                    "document": document,
                    "page_number": page,
                    "section_id": section,
                    "raw_text": raw_text,
                }
                for document, page, section, raw_text in self.citations
            ],
        }
