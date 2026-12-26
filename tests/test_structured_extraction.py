from decimal import Decimal

from copilot.structured import (
    age_on,
    categorise,
    clean_diagnosis,
    classify_page,
    extract_claim,
    parse_date,
    parse_money,
)


def test_normalisers():
    assert parse_money("15,000,00") == Decimal("15000.00")
    assert parse_money("₹84,900") == Decimal("84900.00")
    assert parse_date("14 Oct 2026") == "2026-10-14"
    assert parse_date("2026-10-20") == "2026-10-20"
    dx, code = clean_diagnosis("Dengue fever (A90)")
    assert dx == "Dengue fever"
    assert code == "A90"
    assert categorise("Diet charges for attendant") == "non_payable"
    assert categorise("ICU bed charges") == "icu"
    assert age_on("1970-06-13", "2026-10-14") == 56


def test_classify_page_and_extract_claim():
    assert classify_page("Policy Card\nMember: Naveen Iyer\nSum Insured: 300000") == "policy_card"
    docs = [
        {
            "file_id": "f1",
            "filename": "card.pdf",
            "sha256": "abc",
            "pages": [(1, "Policy Card\nPolicy No: STH2401221\nPlan: Starr Family Floater\nMember: Naveen Iyer\nDOB: 1970-06-13\nSum Insured: 300000")],
            "page_provenance": [[]],
        },
        {
            "file_id": "f2",
            "filename": "bill.pdf",
            "sha256": "def",
            "pages": [(1, "ApolloLite Clinic\nBill No: APO/2026/65010\nParticulars\nRoom rent 2 days 10000\nToiletries 1000\nGrand Total 11000")],
            "page_provenance": [[]],
        },
    ]
    facts, details, reasons = extract_claim(docs, ["abc", "def"])
    assert details["extractor"] == "structured-ocr/v2"
    assert details["policy_context"]["plan_name"] == "Starr Family Floater"
    assert facts.fields["total_billed"].value == Decimal("11000.00")
    assert reasons == []
