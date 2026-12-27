from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from copilot import database
from copilot import main


def test_eval_intake_status_url_and_ready_response_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "eval-api"))
    monkeypatch.setenv("EVAL_HOOK_ENABLED", "true")
    monkeypatch.setenv("EVAL_FILE_BASE_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("EVAL_FILE_ALLOWED_HOSTS", "127.0.0.1")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "http://testserver")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)

    with TestClient(main.app, base_url="http://testserver") as client:
        submitted = client.post(
            "/api/eval/claims",
            json={
                "claim_id": "CONTRACT-1",
                "policy_number": "P-1",
                "files": ["http://127.0.0.1:8765/C1/bill.pdf"],
                "network": False,
            },
        )
        assert submitted.status_code == 202
        assert set(submitted.json()) == {"status_url"}
        status_url = submitted.json()["status_url"]
        assert status_url == "http://testserver/api/eval/claims/CONTRACT-1/status"
        assert client.get("/api/eval/claims/CONTRACT-1/status").json() == {
            "status": "queued"
        }

        ready_at = datetime.now(timezone.utc).isoformat()
        result = {
            "decision": "query",
            "payable_amount": "43743.00",
            "fields": {
                "patient_name": "Test Patient",
                "admission_date": "2026-01-03",
                "discharge_date": "2026-01-04",
                "diagnosis": "Dengue fever",
                "total_billed": "50000.00",
            },
            "fraud_flags": ["total_mismatch"],
            "claim_type": "inpatient",
        }
        db = database.connect()
        try:
            db.execute(
                """UPDATE claims SET status = 'ready', result_json = ?,
                   recommendation_at = ?, updated_at = ? WHERE claim_id = ?""",
                (json.dumps(result), ready_at, ready_at, "CONTRACT-1"),
            )
            db.commit()
        finally:
            db.close()
        response = client.get(status_url)
        assert response.status_code == 200
        payload = response.json()
        assert set(payload) == {"status", "result"}
        assert payload["status"] == "ready"
        assert set(payload["result"]) == {
            "decision",
            "payable_amount",
            "fields",
            "fraud_flags",
            "claim_type",
        }
        assert payload["result"]["decision"] == "query"
        assert payload["result"]["claim_type"] == "inpatient"
        assert payload["result"]["payable_amount"] == 43743
        assert set(payload["result"]["fields"]) == {
            "patient_name",
            "admission_date",
            "discharge_date",
            "diagnosis",
            "total_billed",
        }
        db = database.connect()
        try:
            intake = db.execute(
                "SELECT network_status, network_status_source FROM claims WHERE claim_id = ?",
                ("CONTRACT-1",),
            ).fetchone()
            assert intake["network_status"] == 0
            assert intake["network_status_source"] == "test_hook"
        finally:
            db.close()
