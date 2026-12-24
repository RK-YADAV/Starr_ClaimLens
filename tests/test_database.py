from __future__ import annotations

import sqlite3

import pytest

from copilot import database


@pytest.fixture
def db_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "db"))
    database.init_db()
    return tmp_path


def test_init_db_creates_schema_and_requeues_processing(db_dir):
    db = database.connect()
    try:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "claims",
            "stored_files",
            "audit_events",
            "soap_submissions",
            "users",
            "sessions",
        }.issubset(tables)

        now = database.utcnow()
        db.execute(
            """INSERT INTO claims(
                claim_id, policy_number, file_urls, status, created_at, updated_at
            ) VALUES ('C-PROC', 'P1', '[]', 'processing', ?, ?)""",
            (now, now),
        )
        db.commit()
    finally:
        db.close()

    database.init_db()
    claim = database.claim_record("C-PROC")
    assert claim is not None
    assert claim["status"] == "queued"
    assert database.claim_record("missing") is None


def test_append_audit_is_append_only(db_dir):
    database.append_audit("C1", "system", "created", {"ok": True})
    events = database.audit_for("C1")
    assert len(events) == 1
    assert events[0]["actor"] == "system"
    assert events[0]["action"] == "created"
    assert events[0]["payload"] == {"ok": True}

    db = database.connect()
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute(
                "UPDATE audit_events SET action = 'tampered' WHERE claim_id = 'C1'"
            )
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute("DELETE FROM audit_events WHERE claim_id = 'C1'")
    finally:
        db.close()
