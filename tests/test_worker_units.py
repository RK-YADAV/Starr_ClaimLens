from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from copilot import database
from copilot.worker import (
    _collect_duplicate_hashes,
    _date_flags,
    _read_stored_file,
    _safe_filename,
)


@pytest.fixture
def worker_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "worker-db"))
    database.init_db()
    return tmp_path


def test_safe_filename_sanitizes_and_falls_back():
    assert _safe_filename("http://127.0.0.1:8765/CLM001/scan_01.pdf", 1) == "scan_01.pdf"
    assert _safe_filename("http://127.0.0.1:8765/path/weird%20name!!!.pdf", 2) == "weird_name___.pdf"
    assert _safe_filename("http://127.0.0.1:8765/", 3) == "document-3.bin"


def test_read_stored_file_reuses_extracted_page_provenance(monkeypatch, tmp_path):
    path = tmp_path / "already-extracted.pdf"
    path.write_bytes(b"%PDF-1.4")
    row = {
        "file_id": "file-1",
        "filename": path.name,
        "object_path": str(path),
        "sha256": "hash",
        "classification": "bill",
        "text_content": json.dumps(
            {
                "pages": [
                    {
                        "page": 2,
                        "text": "Room Rent Rs. 100.00",
                        "line_provenance": [
                            {"line": 1, "text": "Room Rent Rs. 100.00", "bbox": [1, 2, 3, 4]}
                        ],
                    }
                ]
            }
        ),
    }

    def unexpected_reextract(_path):
        raise AssertionError("cached page extraction was recomputed")

    monkeypatch.setattr("copilot.worker.extract_document_with_ocr", unexpected_reextract)
    document = _read_stored_file(row)

    assert document["pages"] == [(2, "Room Rent Rs. 100.00")]
    assert document["page_provenance"][0][0]["bbox"] == [1, 2, 3, 4]


def test_date_flags_detect_impossible_and_future_dates():
    assert _date_flags({"admission_date": {"value": None}}, ["f1"]) == []
    assert _date_flags(
        {
            "admission_date": {"value": "not-a-date"},
            "discharge_date": {"value": "2026-01-02"},
        },
        ["f1"],
    ) == []

    flags = _date_flags(
        {
            "admission_date": {"value": "2026-01-05"},
            "discharge_date": {"value": "2026-01-01"},
        },
        ["f1"],
    )
    assert len(flags) == 1
    assert flags[0]["check_id"] == "impossible_dates"

    future = (date.today() + timedelta(days=3)).isoformat()
    future_flags = _date_flags(
        {
            "admission_date": {"value": future},
            "discharge_date": {"value": future},
        },
        ["f1"],
    )
    assert future_flags and future_flags[0]["check_id"] == "impossible_dates"


def test_collect_duplicate_hashes_across_claims(worker_db):
    now = database.utcnow()
    db = database.connect()
    try:
        for claim_id in ("A", "B"):
            db.execute(
                """INSERT INTO claims(
                    claim_id, policy_number, file_urls, status, created_at, updated_at
                ) VALUES (?, 'P1', '[]', 'ready', ?, ?)""",
                (claim_id, now, now),
            )
        db.execute(
            """INSERT INTO stored_files(
                file_id, claim_id, filename, object_path, sha256, media_type,
                classification, text_content, page_count, created_at
            ) VALUES ('f1', 'A', 'a.pdf', '/tmp/a.pdf', 'samehash', 'application/pdf',
                      'bill', '', 1, ?)""",
            (now,),
        )
        db.commit()
    finally:
        db.close()

    matches = _collect_duplicate_hashes("B", ["samehash"])
    assert len(matches) == 1
    assert matches[0]["claim_id"] == "A"
    assert matches[0]["sha256"] == "samehash"
    assert _collect_duplicate_hashes("A", ["samehash"]) == []
    assert _collect_duplicate_hashes("B", []) == []
