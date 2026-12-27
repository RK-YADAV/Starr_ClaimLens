import json
import shutil
from pathlib import Path
from decimal import Decimal

from copilot import database
from copilot.evaluate import apply_core_policy
from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.plan_rules import adjudicate_plan, load_plan, plan_for_name
from copilot.soap import LocalPolicySource, lookup_policy_cached, sync_policies
from copilot.structured import parse_room


def _facts(*, diagnosis="Pneumonia", lines=None, context=None):
    return ClaimFacts(
        fields={
            "diagnosis": FieldValue(diagnosis, "ocr", .99, None),
            "admission_date": FieldValue("2026-10-14", "ocr", .99, None),
            "discharge_date": FieldValue("2026-10-20", "ocr", .99, None),
            "total_billed": FieldValue(Decimal("40100"), "ocr", .99, None),
        },
        lines=lines or [BillLine("Diagnostics", Decimal("40100"), "diagnostics")],
        policy_context=context or {},
    )


def test_plan_citations_are_verbatim_and_sections_are_correct():
    for name in ("smart", "family", "senior"):
        plan = load_plan(name)
        assert plan and plan.unresolved_rules == ()
        clauses = json.loads((Path(__file__).parents[1] / "policies" / name / "v1" / "clauses.json").read_text(encoding="utf-8"))["clauses"]
        quotes = {item["quote"] for item in clauses}
        assert all(ref.quote in quotes for ref in plan.citations)
        assert plan.coverage_clause.section == "2.1"
        assert plan.copay_clause.section == "6.1"


def test_missing_plan_clause_is_unresolved_and_blocks_payment(tmp_path):
    root = tmp_path / "policies"
    shutil.copytree(Path(__file__).parents[1] / "policies", root)
    path = root / "smart" / "v1" / "clauses.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["clauses"] = [item for item in payload["clauses"] if item["section"] != "6.1"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    plan = load_plan("smart", root=root)
    assert any(item.startswith("UNCITED_CLAUSE:copay:6.1") for item in plan.unresolved_rules)
    result = adjudicate_plan(_facts(context={"sum_insured": "100000", "member_age": 70}), plan)
    assert result.decision == "query" and result.payable_amount is None


def test_partial_plan_name_is_ambiguous():
    assert plan_for_name("Starr") is None
    assert plan_for_name("StarrSmartHealth").plan == "smart"


def test_room_rate_without_days_is_unknown_and_dates_can_supply_days():
    room = BillLine("Room rent", Decimal("30000"), "room")
    assert parse_room([room]) == ("room", None, None)
    assert parse_room([room], "2026-11-21", "2026-11-27") == ("room", Decimal("5000.00"), 6)
    stated = BillLine("Room rent @ Rs 5000/day", Decimal("30000"), "room")
    assert parse_room([stated])[1] == Decimal("5000.00")


def test_sum_insured_cap_and_fracture_accident_detection():
    facts = _facts(context={"sum_insured": "20000", "available_sum_insured": "20000", "policy_start_date": "2024-01-01"})
    result = adjudicate_plan(facts, load_plan("family"))
    assert result.payable_amount == Decimal("20000.00")
    assert any(step.rule_id == "sum_insured_cap" for step in result.calculation_steps)
    fracture = _facts(diagnosis="Fracture of radius", context={"sum_insured": "100000", "policy_start_date": "2026-10-01"})
    accident_result = adjudicate_plan(fracture, load_plan("family"))
    assert not any(code.startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period") for code in accident_result.reason_codes)


def test_local_policy_source_does_not_invent_start_date(tmp_path):
    path = tmp_path / "mock.json"
    path.write_text(json.dumps({"P1": {"PolicyNumber": "P1", "PlanName": "Starr Smart Health", "Status": "ACTIVE"}}))
    policy = LocalPolicySource(path).get_policy(" p1 ")
    assert policy["start_date"] is None
    assert policy["member_dob"] is None
    assert policy["sum_insured"] is None


def test_mock_sync_populates_core_policy_as_simulated(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOAP_MODE", "mock")
    policy_path = tmp_path / "mock.json"
    policy_path.write_text(json.dumps({"P1": {"PolicyNumber": "P1", "PlanName": "Starr Smart Health", "Status": "ACTIVE"}}))
    monkeypatch.setenv("MOCK_SOAP_POLICIES", str(policy_path))
    database.init_db()
    db = database.connect()
    try:
        now = database.utcnow()
        db.execute("INSERT INTO claims(claim_id,policy_number,file_urls,status,created_at,updated_at) VALUES ('C1','p1','[]','ready',?,?)", (now, now))
        db.commit()
    finally:
        db.close()
    assert sync_policies() == 1
    db = database.connect()
    try:
        row = db.execute("SELECT * FROM core_policies WHERE policy_number='P1'").fetchone()
        assert row["simulated"] == 1
        assert row["start_date"] is None
    finally:
        db.close()


def test_core_card_ocr_variants_match_and_core_dob_recomputes_age(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    policy_path = tmp_path / "mock.json"
    policy_path.write_text(json.dumps({"P2": {"PolicyNumber": "P2", "PlanName": "Starr Smart Health", "MemberName": "Dinesh Naidu", "MemberDob": "1960-01-02", "SumInsured": "500000.00", "Status": "ACTIVE"}}))
    monkeypatch.setenv("MOCK_SOAP_POLICIES", str(policy_path))
    fingerprint = LocalPolicySource(policy_path).fingerprint()
    database.init_db()
    db = database.connect()
    try:
        db.execute("""INSERT INTO core_policies(policy_number,lookup_status,plan_name,member_name,member_dob,sum_insured,start_date,policy_status,simulated,correlation_id,fetched_at,source_fingerprint)
                      VALUES ('P2','found','Starr Smart Health','Dinesh Naidu','1960-01-02','500000.00',NULL,'ACTIVE',1,'c',?,?)""", (database.utcnow(), fingerprint))
        db.commit()
    finally:
        db.close()
    facts = _facts(context={"plan_name": "StarrSmartHealth", "member_name": "DineshNaidu", "member_dob": None,
                            "sum_insured": "Rs 500,000", "card_policy_number": "P2"})
    apply_core_policy(facts, "p2")
    assert not any(code.startswith("CORE_POLICY_MISMATCH") for code in facts.reason_codes)
    assert facts.policy_context["sources"]["plan_name"] == "card"
    assert facts.policy_context["member_age"] == 66


def test_mock_source_change_invalidates_cached_not_found(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    policy_path = tmp_path / "mock.json"
    policy_path.write_text("{}")
    monkeypatch.setenv("MOCK_SOAP_POLICIES", str(policy_path))
    database.init_db()
    assert lookup_policy_cached("P3")["lookup_status"] == "not_found"
    policy_path.write_text(json.dumps({"P3": {"PolicyNumber": "P3", "PlanName": "Starr Senior Care", "Status": "ACTIVE"}}))
    refreshed = lookup_policy_cached("P3")
    assert refreshed["lookup_status"] == "found"
    assert refreshed["plan_name"] == "Starr Senior Care"
