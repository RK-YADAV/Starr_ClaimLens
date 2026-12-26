from __future__ import annotations

from decimal import Decimal
from dataclasses import FrozenInstanceError

import pytest

from copilot.models import AdjudicationPayload, BillLine, CalculationStep, Decision


def test_bill_line_requires_finite_non_negative_decimal():
    line = BillLine("Room", Decimal("10.00"), "room")
    assert line.amount == Decimal("10.00")

    with pytest.raises(TypeError, match="finite Decimal"):
        BillLine("Room", 10.0, "room")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="finite Decimal"):
        BillLine("Room", Decimal("NaN"), "room")

    with pytest.raises(ValueError, match="negative"):
        BillLine("Room", Decimal("-1.00"), "room")


def test_adjudication_payload_is_immutable_and_keeps_exact_citations():
    decision = Decision(
        decision="partial",
        payable_amount=Decimal("75.00"),
        reason_codes=["ROOM_RENT_LIMIT"],
        calculation_steps=[
            CalculationStep(
                rule_id="room_rent_proportion",
                line_description="Room rent",
                inputs={"billed": Decimal("100.00"), "ratio": Decimal("0.75")},
                output=Decimal("75.00"),
                clause_ref={
                    "document": "policy.pdf",
                    "page": 4,
                    "section": "3.1",
                    "quote": "Room rent is capped.",
                },
            )
        ],
    )
    payload = AdjudicationPayload.from_decision(
        decision,
        fraud_flags=["total_mismatch"],
        citations=[
            {
                "document": "policy.pdf",
                "page": 4,
                "section": "3.1",
                "quote": "Room rent is capped.",
            }
        ],
    )

    assert payload.payable_amount == Decimal("75.00")
    assert payload.deduction_breakdown == (("room_rent_proportion", "Room rent", "25.00"),)
    assert payload.as_dict()["citations"][0]["page_number"] == 4
    with pytest.raises(FrozenInstanceError):
        payload.decision = "approve"  # type: ignore[misc]

    serialized = payload.as_dict()
    serialized["reason_codes"].append("MUTATED")
    assert payload.reason_codes == ("ROOM_RENT_LIMIT",)


def test_adjudication_payload_rehydrates_immutable_persisted_values():
    payload = AdjudicationPayload(
        decision="query",
        payable_amount=None,
        deduction_breakdown=(("copay", "Allowed amount", "10.00"),),
        reason_codes=("POLICY_CONTEXT_UNAVAILABLE:waiting_period:initial_30_days",),
        fraud_flags=("total_mismatch",),
        citations=(("policy.pdf", 2, "3.1", "Waiting period."),),
    )
    restored = AdjudicationPayload.from_dict(payload.as_dict())
    assert restored == payload
