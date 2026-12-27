import json
import shutil
from pathlib import Path
from decimal import Decimal
import sqlite3
import yaml

from copilot import database
from copilot.evaluate import _available_sum_insured, _record_bill_fingerprints, apply_core_policy
from copilot.models import BillLine, ClaimFacts, Decision, FieldValue
from copilot.plan_rules import _contains_phrase, adjudicate_plan, load_plan, plan_for_name
from scripts.manage_policy_versions import check_registry, create_next_version, lock_versions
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


def test_soap_plan_alias_without_status_matches_card_and_recomputes_age(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    policy_path = tmp_path / "mock.json"
    policy_path.write_text(json.dumps({"P2": {"PolicyNumber": "P2", "PlanName": "Starr Smart Health", "MemberName": "Dinesh Naidu", "MemberDob": "1960-01-02", "SumInsured": "500000.00", "Status": "ACTIVE"}}))
    monkeypatch.setenv("MOCK_SOAP_POLICIES", str(policy_path))
    fingerprint = LocalPolicySource(policy_path).fingerprint()
    database.init_db()
    db = database.connect()
    try:
        db.execute("""INSERT INTO core_policies(policy_number,lookup_status,plan_name,member_name,member_dob,sum_insured,start_date,policy_status,simulated,correlation_id,fetched_at,source_fingerprint)
                      VALUES ('P2','found','SMART','Dinesh Naidu','1960-01-02','500000.00',NULL,NULL,1,'c',?,?)""", (database.utcnow(), fingerprint))
        db.commit()
        for card_plan, core_plan in (
            ("StarrSmartHealth", "SMART"),
            ("Starr Family Floater", "FAMILY"),
            ("Starr Senior Care", "SENIOR"),
        ):
            db.execute("UPDATE core_policies SET plan_name=? WHERE policy_number='P2'", (core_plan,))
            db.commit()
            facts = _facts(context={"plan_name": card_plan, "member_name": "DineshNaidu", "member_dob": None,
                                    "sum_insured": "Rs 500,000", "card_policy_number": "P2"})
            apply_core_policy(facts, "p2")
            assert not any(code.startswith("CORE_POLICY_MISMATCH") for code in facts.reason_codes)
            assert "POLICY_STATUS_UNKNOWN" not in facts.reason_codes
            assert facts.policy_context["sources"]["plan_name"] == "card"
            assert facts.policy_context["member_age"] == 66
    finally:
        db.close()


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


def test_missing_document_is_visible_but_does_not_force_query():
    facts = _facts(context={"sum_insured": "100000", "policy_start_date": "2020-01-01", "member_age": 45})
    facts.reason_codes.append("MISSING_DOCUMENT:prescription")
    result = adjudicate_plan(facts, load_plan("family", version="v1"))
    assert result.decision == "approve"
    assert "MISSING_DOCUMENT:prescription" in result.reason_codes


def test_missing_diagnosis_always_forces_query():
    facts = _facts(diagnosis=None, context={"sum_insured": "100000", "policy_start_date": "2020-01-01", "member_age": 45})
    result = adjudicate_plan(facts, load_plan("family", version="v1"))
    assert result.decision == "query"
    assert "DIAGNOSIS_MISSING" in result.reason_codes


def test_waiting_period_phrases_match_plurals_as_whole_words():
    assert _contains_phrase("history of cataracts", "cataract")
    assert _contains_phrase("scheduled knee replacements", "knee replacement")
    assert not _contains_phrase("subcataract", "cataract")
    assert not _contains_phrase("knee replacementless pain", "knee replacement")


def test_exact_duplicate_bills_are_counted_once_and_conflicts_are_reported():
    same = "Hospital Bill No: B-1\nParticulars\nTreatment 10000\nGrand Total 10000"
    different = "Hospital Bill No: B-1\nParticulars\nTreatment 12000\nGrand Total 12000"
    docs = [
        {"file_id": "1", "filename": "a.pdf", "pages": [(1, same)]},
        {"file_id": "2", "filename": "b.pdf", "pages": [(1, same)]},
        {"file_id": "3", "filename": "c.pdf", "pages": [(1, different)]},
    ]
    facts, details, _ = __import__("copilot.structured", fromlist=["extract_claim"]).extract_claim(docs)
    assert len(details["bills"]) == 2
    assert len(facts.lines) == 2
    assert details["duplicate_bills_within_claim"] == ["B-1"]
    assert details["duplicate_bill_conflicts"] == ["B-1"]


def test_bill_reused_by_another_claim_remains_a_blocking_fraud_signal(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "cross-bill"))
    database.init_db()
    bill = {"bill_no": "B-9", "hospital": "Starr Hospital", "stated_total": "10000", "lines": [{"description": "Treatment", "amount": "10000"}]}
    _record_bill_fingerprints("CLAIM-A", [bill])
    findings = _record_bill_fingerprints("CLAIM-B", [bill])
    assert findings and findings[0]["other_claim_id"] == "CLAIM-A"


def test_remaining_sum_insured_uses_claim_policy_year_excludes_self_and_reserves_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    database.init_db()
    db = database.connect()
    try:
        now = database.utcnow()
        items = [
            ("OTHER-IN-YEAR", "2025-07-01", "70000", "pending"),
            ("OTHER-NEXT-YEAR", "2026-06-01", "40000", "accepted"),
            ("CURRENT", "2026-05-31", "15000", "accepted"),
        ]
        for claim_id, admission, amount, status in items:
            db.execute(
                "INSERT INTO claims(claim_id,policy_number,file_urls,status,result_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (claim_id, "P1", "[]", "ready", json.dumps({"fields": {"admission_date": admission}}), now, now),
            )
            db.execute(
                "INSERT INTO soap_submissions(idempotency_key,claim_id,decision_version,decision,payable_amount,status,simulated,correlation_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"key-{claim_id}", claim_id, 1, "approve", amount, status, 0, "corr", now, now),
            )
        db.commit()
        available = _available_sum_insured("P1", "2020-06-01", "100000", admission_date="2026-05-31", claim_id="CURRENT", db=db)
    finally:
        db.close()
    assert available == Decimal("30000.00")


def test_unknown_configured_rule_forces_query(tmp_path):
    root = tmp_path / "policies"
    shutil.copytree(Path(__file__).parents[1] / "policies", root)
    rules_path = root / "smart" / "v1" / "rules.yaml"
    rules_path.write_text(rules_path.read_text(encoding="utf-8") + "\nfuture_rule:\n  enabled: true\n", encoding="utf-8")
    plan = load_plan("smart", root=root, version="v1")
    assert "UNSUPPORTED_RULE_FIELD:future_rule" in plan.unresolved_rules
    result = adjudicate_plan(_facts(context={"sum_insured": "100000", "policy_start_date": "2020-01-01", "member_age": 45}), plan)
    assert result.decision == "query"


def test_policy_version_tool_checks_locks_ranges_and_creates_next_version(tmp_path):
    root = tmp_path / "policies"
    shutil.copytree(Path(__file__).parents[1] / "policies", root)
    assert check_registry(root) == []

    registry_path = root / "registry.yaml"
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    smart_v2 = next(item for item in registry["versions"] if item["plan"] == "smart" and item["version"] == "v2")
    smart_v2["effective_from"] = "2027-01-02"
    registry_path.write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")
    assert any(error.startswith("DATE_GAP:smart") for error in check_registry(root))
    smart_v2["effective_from"] = "2026-12-31"
    registry_path.write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")
    assert any(error.startswith("DATE_OVERLAP:smart") for error in check_registry(root))
    smart_v2["effective_from"] = "2027-01-01"
    registry_path.write_text(yaml.safe_dump(registry, sort_keys=False), encoding="utf-8")

    new_version = create_next_version("smart", "2028-01-01", root)
    assert new_version == "v3"
    assert any(error.startswith("UNLOCKED_VERSION_FILE:smart/v3/") for error in check_registry(root))
    assert lock_versions(root) == []
    assert check_registry(root) == []

    wording = root / "smart" / "v1" / "wording.pdf"
    wording.write_bytes(wording.read_bytes() + b"tamper")
    assert any(error.startswith("RELEASED_VERSION_EDITED:smart/v1/wording.pdf") for error in check_registry(root))


def test_core_policy_refresh_preserves_network_skips_corrected_and_decided_claims(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "core-sync"))
    database.init_db()
    db = database.connect()
    try:
        now = database.utcnow()
        rows = [
            ("CLEAN", "ready", {"fields": {"admission_date": {"value": "2027-01-02"}}}),
            ("CORRECTED", "ready", {"fields": {"patient_name": {"value": "Officer Name", "provenance": "human"}}}),
            ("DECIDED", "decided", {"fields": {}}),
        ]
        for claim_id, status, details in rows:
            db.execute(
                "INSERT INTO claims(claim_id,policy_number,file_urls,status,result_json,details_json,network_status,network_status_source,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (claim_id, "P1", "[]", status, json.dumps({"decision": "query", "fields": {}}), json.dumps(details), 0, "officer", now, now),
            )
        db.commit()
    finally:
        db.close()

    calls = []
    def fake_evaluate(claim_id, policy_number, documents, hashes, **kwargs):
        calls.append((claim_id, kwargs.get("network_status"), kwargs.get("network_status_source")))
        return {"decision": "query", "fields": {}}, {"fields": {}}, Decision("query", None, [], [])
    monkeypatch.setattr("copilot.evaluate.evaluate_claim", fake_evaluate)
    from copilot.soap import _reevaluate_ready_claims
    _reevaluate_ready_claims("P1", {"start_date": {"before": None, "after": "2020-01-01"}})

    assert calls == [("CLEAN", False, "officer")]
    assert database.claim_record("DECIDED")["result_json"] == json.dumps({"decision": "query", "fields": {}})
    assert json.loads(database.claim_record("CORRECTED")["details_json"])["fields"]["patient_name"]["provenance"] == "human"
