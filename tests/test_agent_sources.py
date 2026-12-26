from decimal import Decimal

from copilot.agents import sources


def test_ocr_pages_json_and_plain():
    raw_json = '{"pages":[{"page":1,"text":"Hello","line_provenance":[{"line":1,"text":"Hello","confidence":0.85,"bbox":[0,0,1,1]}]}]}'
    pages = sources.ocr_pages(raw_json)
    assert len(pages) == 1
    assert pages[0].lines[0].confidence == Decimal("0.85")
    assert len(sources.low_confidence_lines(pages)) == 1

    plain = sources.ocr_pages("Plain line 1\nPlain line 2")
    assert len(plain) == 1
    assert plain[0].page == 1
    assert len(plain[0].lines) == 2


def test_reason_label_parameterised():
    assert "waiting period" in sources.reason_label("POLICY_CONTEXT_UNAVAILABLE:waiting_period:cataract").casefold()
    assert "missing" in sources.reason_label("DOCUMENT_MISSING:bill").casefold()
    assert "disagrees" in sources.reason_label("CORE_POLICY_MISMATCH:sum_insured").casefold()


def test_flag_evidence_both_duplicate_shapes():
    files = {"f1": {"filename": "scan.pdf"}}
    ev_a = sources.flag_evidence(
        {"check_id": "duplicate_bill", "compared_values": {"within_claim": ["B1"], "fingerprint_matches": [{"bill_no": "B2", "other_claim_id": "CLM032"}]}, "affected_pages": ["f1"]},
        files,
    )
    assert any(i["kind"] == "duplicate_within" for i in ev_a.items)
    assert any(i["kind"] == "duplicate_across" and i["other_claim_id"] == "CLM032" for i in ev_a.items)

    ev_b = sources.flag_evidence(
        {"check_id": "duplicate_bill", "compared_values": [{"bill_no": "B3", "kept": "a.pdf", "duplicate": "b.pdf"}], "affected_pages": [{"file_id": "f1", "page": 2}]},
        files,
    )
    assert ev_b.items[0]["kind"] == "duplicate_within"
    assert ev_b.items[0]["bill_no"] == "B3"


def test_line_rows_reconcile():
    details = {
        "files": [{"file_id": "f1", "filename": "bill.pdf"}],
        "lines": [
            {"description": "Room", "amount": "1000.00", "category": "room", "evidence": {"file_id": "f1", "page": 1, "line": 2}},
            {"description": "Kit", "amount": "500.00", "category": "non_payable", "evidence": {"file_id": "f1", "page": 1, "line": 3}},
        ],
        "calculation_steps": [
            {"rule_id": "exclusion", "line_description": "Kit", "inputs": {"billed": "500.00"}, "output": "0.00", "clause_ref": {"section": "5.1"}},
            {"rule_id": "line_payable", "line_description": "Room", "inputs": {"billed": "1000.00"}, "output": "1000.00", "clause_ref": None},
            {"rule_id": "line_payable", "line_description": "Kit", "inputs": {"billed": "500.00"}, "output": "0.00", "clause_ref": None},
        ],
    }
    rows = sources.line_rows(details)
    assert len(rows) == 2
    assert sum(r.billed for r in rows) == Decimal("1500.00")
    assert sum(r.payable for r in rows) == Decimal("1000.00")
