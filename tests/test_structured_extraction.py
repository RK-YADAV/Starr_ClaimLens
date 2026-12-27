from decimal import Decimal

from copilot.structured import (
    age_on,
    categorise,
    clean_diagnosis,
    clean_name,
    classify_page,
    extract_claim,
    PageData,
    parse_room,
    parse_date,
    parse_bill,
    parse_money,
    Token,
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


def test_pipe_separated_label_values_are_extracted():
    docs = [{
        "file_id": "discharge-1",
        "filename": "discharge.pdf",
        "pages": [(1, "Final Diagnosis:\nDiagnosis: | Pneumonia (J18.9)\nAdmission Date: | 2026-10-14")],
    }]
    facts, details, _reasons = extract_claim(docs)
    assert facts.fields["diagnosis"].value == "Pneumonia"
    assert facts.policy_context["diagnosis_code"] == "J18.9"
    assert facts.fields["admission_date"].value == "2026-10-14"


def test_policy_card_classification_accepts_multiline_labels_and_ocr_names():
    text = "Policy No: STH2400123\nPlan Name: Starr Smart Health\nSum Insured: 500000"
    assert classify_page(text) == "policy_card"
    docs = [{"file_id": "card", "filename": "card.pdf", "pages": [(1, "Member Name: lyer\nMember Name: PrakashSaxena")]}]
    facts, _details, _reasons = extract_claim(docs)
    assert facts.fields["patient_name"].value == "Iyer"
    assert clean_name("PrakashSaxena") == "Prakash Saxena"


def test_clean_diagnosis_repairs_garbled_pneumonia_icd_code():
    assert clean_diagnosis("Pneumonia ()18.9)") == ("Pneumonia", "J18.9")


def test_parse_bill_pairs_separate_description_and_amount_columns():
    page = PageData(
        file_id="bill-1",
        filename="bill.pdf",
        sha256="hash",
        page=1,
        text=(
            "Room rent Rs. 5000/day x 6\n"
            "Room Rent\n30000.00\n"
            "Medicines\n4800.00\n"
            "Grand Total\n34800.00"
        ),
        tokens=[
            Token("Room rent Rs. 5000/day x 6", bbox=[0.25, 0.28, 0.56, 0.31], cy=0.295),
            Token("Room Rent", bbox=[0.05, 0.35, 0.25, 0.37], cy=0.36, line=2),
            Token("30000.00", bbox=[0.76, 0.36, 0.90, 0.38], cy=0.37, line=3),
            Token("Medicines", bbox=[0.05, 0.39, 0.30, 0.41], cy=0.40, line=4),
            Token("4800.00", bbox=[0.76, 0.40, 0.90, 0.42], cy=0.41, line=5),
            Token("Grand Total", bbox=[0.05, 0.51, 0.25, 0.53], cy=0.52, line=6),
            Token("34800.00", bbox=[0.76, 0.52, 0.90, 0.54], cy=0.53, line=7),
        ],
    )

    bill = parse_bill(page)

    assert [(line.description, line.amount) for line in bill["lines"]] == [
        ("Room Rent Room rent Rs. 5000/day x 6", Decimal("30000.00")),
        ("Medicines", Decimal("4800.00")),
    ]
    assert bill["stated_total"] == Decimal("34800.00")
    assert bill["line_sum"] == Decimal("34800.00")
    assert bill["lines"][0].evidence.bbox == [0.05, 0.35, 0.90, 0.38]
    assert parse_room(bill["lines"]) == ("room", Decimal("5000.00"), 6)
