from __future__ import annotations

import pytest

from copilot import database, soap


@pytest.fixture
def soap_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "soap-db"))
    monkeypatch.setenv("SOAP_MODE", "mock")
    database.init_db()
    return tmp_path


def test_submit_accepts_and_reuses_idempotent_key(soap_db):
    first = soap.submit("CLM-SOAP-1", "approve", "100.00")
    assert first["status"] == "accepted"
    assert first["simulated"] is True
    assert first["reused"] is False
    assert first["response_code"] == "SIMULATED_ACCEPTED"
    assert first["correlation_id"]

    second = soap.submit("CLM-SOAP-1", "approve", "100.00")
    assert second["reused"] is True
    assert second["idempotency_key"] == first["idempotency_key"]
    assert second["correlation_id"] == first["correlation_id"]

    db = database.connect()
    try:
        count = db.execute(
            "SELECT COUNT(*) FROM soap_submissions WHERE claim_id = ?",
            ("CLM-SOAP-1",),
        ).fetchone()[0]
        assert count == 1
    finally:
        db.close()


def test_submit_rejects_non_mock_mode(soap_db, monkeypatch):
    monkeypatch.setenv("SOAP_MODE", "external")
    with pytest.raises(RuntimeError, match="SOAP_EXTERNAL_ADAPTER_NOT_IMPLEMENTED"):
        soap.submit("CLM-SOAP-2", "approve", "50.00")


def test_reconcile_missing_and_matching_submission(soap_db):
    assert soap.reconcile("missing-claim") is None

    soap.submit("CLM-SOAP-3", "approve", "25.50")
    result = soap.reconcile("CLM-SOAP-3")
    assert result is not None
    assert result["claim_id"] == "CLM-SOAP-3"
    assert result["submission_status"] == "accepted"
    assert result["core_status"] == "approve"
    assert result["matches"] is True
    assert result["simulated"] is True
