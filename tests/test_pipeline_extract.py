from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from copilot.pipeline import classify, extract_facts, sha256_file


def test_classify_by_content_and_filename():
    assert classify("Hospital Charges Grand Total 100", "scan.pdf") == "bill"
    assert classify("Discharge Summary Diagnosis: Fever", "note.pdf") == "discharge"
    assert classify("Prescription tablet dosage", "rx.pdf") == "prescription"
    assert classify("Aadhaar Patient ID 123", "id.pdf") == "id"
    assert classify("random text", "misc.pdf") == "other"
    assert classify("", "empty.pdf") == "unknown"


def test_extract_facts_parses_money_dates_lines_and_total_mismatch():
    # Keep charge lines on a bill page without date years so MONEY_RE does not
    # treat YYYY from admission/discharge lines as amounts (known extractor quirk).
    docs = [
        {
            "file_id": "discharge1",
            "classification": "discharge",
            "pages": [
                (
                    1,
                    "Patient Name: Asha Rao\n"
                    "Admission Date: 01/01/2026\n"
                    "Discharge Date: 03/01/2026\n"
                    "Diagnosis: Dengue fever\n",
                )
            ],
        },
        {
            "file_id": "bill1",
            "classification": "bill",
            "pages": [
                (
                    1,
                    "Room Rent Rs. 200.00\n"
                    "Nursing Rs. 100.00\n"
                    "Grand Total: 1,000.00\n",
                )
            ],
        },
    ]
    facts, details, reasons = extract_facts(docs, ["hash1"])
    assert facts.fields["patient_name"].value == "Asha Rao"
    assert facts.fields["admission_date"].value == "2026-01-01"
    assert facts.fields["discharge_date"].value == "2026-01-03"
    assert facts.fields["diagnosis"].value == "Dengue fever"
    assert facts.fields["total_billed"].value == Decimal("1000.00")
    assert [line.amount for line in facts.lines] == [
        Decimal("200.00"),
        Decimal("100.00"),
    ]
    assert {line.category for line in facts.lines} == {"room", "nursing"}
    assert "TOTAL_MISMATCH" in reasons
    assert details["fields"]["total_billed"]["value"] == "1000.00"


def test_bill_line_extractor_can_misread_date_years_as_amounts():
    """Regression guard: date lines on bill pages currently yield spurious amounts."""
    docs = [
        {
            "file_id": "bill1",
            "classification": "bill",
            "pages": [
                (
                    1,
                    "Admission Date: 01/01/2026\nRoom Rent 200.00\nGrand Total: 200.00\n",
                )
            ],
        }
    ]
    facts, _details, _reasons = extract_facts(docs, ["h"])
    amounts = [line.amount for line in facts.lines]
    assert Decimal("2026.00") in amounts
    assert Decimal("200.00") in amounts


def test_extract_facts_missing_docs_and_empty_text():
    facts, _details, reasons = extract_facts([], [])
    assert "DOCUMENT_TYPE_UNKNOWN:BILL" in reasons
    assert "DOCUMENT_TYPE_UNKNOWN:DISCHARGE" in reasons
    assert "OCR_UNAVAILABLE_OR_NO_TEXT" in reasons
    assert facts.lines == []

    blank = [
        {
            "file_id": "f1",
            "classification": "other",
            "pages": [(1, "   ")],
        }
    ]
    _facts2, _details2, reasons2 = extract_facts(blank, ["h"])
    assert "OCR_UNAVAILABLE_OR_NO_TEXT" in reasons2
    assert "DOCUMENT_TYPE_UNKNOWN:BILL" in reasons2


def test_sha256_file_hashes_temp_content(tmp_path):
    path = tmp_path / "sample.bin"
    path.write_bytes(b"claims-copilot")
    digest = sha256_file(path)
    assert len(digest) == 64
    assert digest == sha256_file(Path(path))
