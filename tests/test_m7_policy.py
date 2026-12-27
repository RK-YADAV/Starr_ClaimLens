from __future__ import annotations

from datetime import date
from decimal import Decimal

from copilot.evaluate import _claim_type_from_evidence
from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.plan_rules import adjudicate_plan, load_plan, load_plan_for_date, plan_for_name


def _facts(
    *,
    admission: str = "2027-01-01",
    discharge: str = "2027-01-01",
    diagnosis: str = "Dialysis",
    amount: str = "50000",
    age: int | None = 70,
    network: bool | None = False,
    claim_type: str = "daycare",
    room: bool = False,
) -> ClaimFacts:
    lines = [BillLine("Procedure and hospital charges", Decimal(amount), "diagnostics")]
    context = {
        "policy_start_date": "2020-01-01",
        "sum_insured": "100000" if room else "500000",
        "member_age": age,
        "network_status": network,
        "claim_type": claim_type,
        "hospital": "Starr City Hospital",
    }
    if room:
        lines = [
            BillLine("Room rent", Decimal("10000"), "room"),
            BillLine("Nursing", Decimal("1000"), "nursing"),
            BillLine("Admission kit", Decimal("1000"), "non_payable"),
        ]
        context.update({"room_rate_per_day": "5000", "room_rate_source": "stated"})
    return ClaimFacts(
        fields={
            "admission_date": FieldValue(admission, "test", 1.0, None),
            "discharge_date": FieldValue(discharge, "test", 1.0, None),
            "diagnosis": FieldValue(diagnosis, "test", 1.0, None),
        },
        lines=lines,
        policy_context=context,
    )


def test_policy_registry_selects_both_sides_of_m7_cutoff():
    before = load_plan_for_date("senior", date(2026, 12, 31))
    after = load_plan_for_date("senior", date(2027, 1, 1))
    assert before and before.version == "v1"
    assert before.effective_to == "2026-12-31"
    assert after and after.version == "v2"
    assert after.effective_from == "2027-01-01"
    assert plan_for_name("Starr Senior Care", admission_date="2026-12-31").version == "v1"
    assert plan_for_name("Starr Senior Care", admission_date="2027-01-01").version == "v2"


def test_discharge_summary_or_same_date_classifies_daycare():
    facts = _facts(admission="2027-01-01", discharge="2027-01-02")
    docs = [{"classification": "discharge", "pages": [(1, "Patient treated as day-care and discharged.")]}]
    assert _claim_type_from_evidence(facts, docs) == ("daycare", "discharge_summary")
    same_day = _facts(admission="2027-01-01", discharge="2027-01-01")
    assert _claim_type_from_evidence(same_day, []) == ("daycare", "same_day_admission_discharge")
    inpatient = _facts(admission="2027-01-01", discharge="2027-01-02")
    assert _claim_type_from_evidence(inpatient, []) == ("inpatient", "default")


def test_daycare_skips_room_proportion_but_keeps_nonpayables():
    plan = load_plan_for_date("smart", "2027-01-01")
    assert plan
    result = adjudicate_plan(_facts(room=True, amount="12000"), plan)
    step_ids = [step.rule_id for step in result.calculation_steps]
    assert "room_rent_proportion" not in step_ids
    assert "exclusion" in step_ids
    assert result.payable_amount == Decimal("8250.00")
    assert "CLAIM_TYPE_DAYCARE" in result.reason_codes


def test_pre_cutoff_daycare_keeps_legacy_under_24_hour_and_room_rules():
    facts = _facts(room=True, amount="12000", admission="2026-12-31", discharge="2026-12-31")
    plan = load_plan_for_date("smart", "2026-12-31")
    assert plan and plan.version == "v1"
    result = adjudicate_plan(facts, plan)
    step_ids = [step.rule_id for step in result.calculation_steps]
    assert "room_rent_proportion" in step_ids
    assert "HOSPITALISATION_UNDER_24H_REVIEW" in result.reason_codes


def test_senior_age_and_network_copays_stack_at_thirty_percent_cap():
    plan = load_plan_for_date("senior", "2027-01-01")
    assert plan
    result = adjudicate_plan(_facts(amount="50000", room=False), plan)
    assert result.payable_amount == Decimal("35000.00")
    age_step = next(step for step in result.calculation_steps if step.rule_id == "copay")
    network_step = next(step for step in result.calculation_steps if step.rule_id == "network_copay")
    assert age_step.inputs["percent"] == Decimal("20")
    assert network_step.inputs["requested_percent"] == Decimal("15")
    assert network_step.inputs["applied_percent_points"] == Decimal("10")
    assert network_step.inputs["total_copay_percent"] == Decimal("30")


def test_smart_age_and_non_network_copay_are_added():
    plan = load_plan_for_date("smart", "2027-01-01")
    assert plan
    result = adjudicate_plan(_facts(amount="50000", age=61), plan)
    assert result.payable_amount == Decimal("37500.00")


def test_network_hospital_gets_only_applicable_age_copay():
    plan = load_plan_for_date("senior", "2027-01-01")
    assert plan
    facts = _facts(amount="50000", network=True, claim_type="inpatient", admission="2027-01-01", discharge="2027-01-02")
    result = adjudicate_plan(facts, plan)
    assert result.payable_amount == Decimal("40000.00")
    assert not any(step.rule_id == "network_copay" for step in result.calculation_steps)


def test_unknown_network_status_holds_recommendation_until_officer_confirms():
    plan = load_plan_for_date("smart", "2027-01-01")
    assert plan
    result = adjudicate_plan(_facts(amount="50000", network=None, age=65), plan)
    assert result.decision == "query"
    assert result.payable_amount == Decimal("45000.00")
    assert "POLICY_CONTEXT_UNAVAILABLE:network_status" in result.reason_codes


def test_all_v2_change_citations_are_present_in_each_plan():
    from pathlib import Path
    import json

    root = Path(__file__).parents[1] / "policies"
    for name in ("smart", "family", "senior"):
        plan = load_plan_for_date(name, "2027-01-01")
        assert plan and not plan.unresolved_rules
        clauses = json.loads((root / name / "v2" / "clauses.json").read_text(encoding="utf-8"))["clauses"]
        quotes = {item["quote"] for item in clauses}
        assert plan.day_care_clause and plan.day_care_clause.quote in quotes
        assert plan.network_copay_clause and plan.network_copay_clause.quote in quotes
