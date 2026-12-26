from copilot.narrative import build_narrative, inr


def test_inr_indian_grouping():
    assert inr("5000000") == "₹50,00,000"
    assert inr("83900.00") == "₹83,900"
    assert inr("83766.67") == "₹83,766.67"
    assert inr(None) == "—"


def test_build_narrative_structure():
    result = {
        "decision": "query",
        "payable_amount": "83900.00",
        "fields": {
            "patient_name": "Naveen Iyer",
            "admission_date": "2026-10-14",
            "discharge_date": "2026-10-20",
            "diagnosis": "Pneumonia",
            "total_billed": "84900.00",
        },
    }
    details = {
        "policy_context": {"plan_name": "Starr Family Floater", "sum_insured": "300000", "member_age": 56, "hospital": "ApolloLite Clinic"},
        "lines": [{"description": "Toiletries", "amount": "1000.00", "category": "non_payable"}],
        "calculation_steps": [
            {"rule_id": "exclusion", "line_description": "Toiletries", "inputs": {"billed": "1000.00"}, "output": "0.00", "clause_ref": None}
        ],
        "flags": [{"check_id": "duplicate_bill", "summary": "1 bill submitted more than once."}],
        "reason_codes": ["DUPLICATE_BILL"],
        "files": [{"filename": "scan_01.pdf", "classification": "bill", "page_count": 1}],
        "policy": {"plan": "family", "version": "family/v1"},
    }
    narr = build_narrative("CLM007", "STH2401221", result, details)
    assert narr["generation_source"] == "python_template"
    assert len(narr["executive"]["paragraphs"]) == 4
    assert len(narr["checks"]) == 12
    assert "en" in narr["notice"] and "hi" in narr["notice"]
    assert "CLM" not in " ".join(narr["notice"]["en"]["requests"])
