from decimal import Decimal

from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.plan_rules import adjudicate_plan, load_plan, plan_for_name


def test_plan_for_name_maps_all_three_plans():
    assert plan_for_name("Starr Smart Health").plan == "smart"
    assert plan_for_name("Starr Family Floater").plan == "family"
    assert plan_for_name("Starr Senior Care").plan == "senior"
    assert plan_for_name("Unknown Plan") is None


def test_adjudicate_plan_family_non_payable():
    plan = load_plan("family")
    assert plan is not None
    facts = ClaimFacts(
        fields={
            "diagnosis": FieldValue("Pneumonia", "ocr", 0.99, None),
            "admission_date": FieldValue("2026-10-14", "ocr", 0.99, None),
            "discharge_date": FieldValue("2026-10-20", "ocr", 0.99, None),
            "total_billed": FieldValue(Decimal("11000.00"), "ocr", 0.99, None),
        },
        lines=[
            BillLine("Room rent 2 days", Decimal("10000.00"), "room"),
            BillLine("Toiletries", Decimal("1000.00"), "non_payable"),
        ],
        policy_context={"policy_start_date": "2024-01-01", "room_rate_per_day": "5000", "room_days": 2},
    )
    dec = adjudicate_plan(facts, plan)
    assert dec.decision == "partial"
    assert dec.payable_amount == Decimal("10000.00")


def test_adjudicate_plan_senior_copay():
    plan = load_plan("senior")
    assert plan is not None
    facts = ClaimFacts(
        fields={
            "diagnosis": FieldValue("Dengue fever", "ocr", 0.99, None),
            "admission_date": FieldValue("2026-10-14", "ocr", 0.99, None),
            "total_billed": FieldValue(Decimal("10000.00"), "ocr", 0.99, None),
        },
        lines=[BillLine("Diagnostics", Decimal("10000.00"), "diagnostics")],
        policy_context={"policy_start_date": "2024-01-01"},
    )
    dec = adjudicate_plan(facts, plan)
    assert dec.decision == "partial"
    assert dec.payable_amount == Decimal("8000.00")
