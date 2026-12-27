from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from copilot import database
from copilot import main


BOOTSTRAP_PASSWORD = "Local-Only-Admin-Password-2026!"


def _login(client: TestClient, username: str, password: str) -> dict:
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def _seed_ready_claim(claim_id: str = "WB-1", *, with_file: bool = False, data_dir: Path | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    result = {
        "decision": "approve",
        "payable_amount": "100.00",
        "fields": {
            "patient_name": "Test Patient",
            "admission_date": "2026-01-01",
            "discharge_date": "2026-01-02",
            "diagnosis": "Test",
            "total_billed": "100.00",
        },
        "fraud_flags": [],
        "claim_type": "inpatient",
    }
    details = {
        "fields": {
            "patient_name": {
                "value": "Test Patient",
                "provenance": "extracted",
                "confidence": None,
                "source": None,
                "review_required": True,
            },
            "total_billed": {
                "value": "100.00",
                "provenance": "extracted",
                "confidence": None,
                "source": None,
                "review_required": True,
            },
        },
        "files": [],
    }
    db = database.connect()
    try:
        db.execute(
            """INSERT INTO claims(
                claim_id, policy_number, file_urls, status, result_json, details_json,
                created_at, updated_at, recommendation_at
            ) VALUES (?, 'TEST-POLICY', '[]', 'ready', ?, ?, ?, ?, ?)""",
            (claim_id, json.dumps(result), json.dumps(details), now, now, now),
        )
        if with_file and data_dir is not None:
            objects = data_dir / "objects" / claim_id
            objects.mkdir(parents=True, exist_ok=True)
            path = objects / "safe.pdf"
            path.write_bytes(b"%PDF-1.4 test")
            db.execute(
                """INSERT INTO stored_files(
                    file_id, claim_id, filename, object_path, sha256, media_type,
                    classification, text_content, page_count, created_at
                ) VALUES ('file-safe', ?, 'safe.pdf', ?, 'abc', 'application/pdf',
                          'bill', '', 1, ?)""",
                (claim_id, str(path), now),
            )
            outside = data_dir / "outside.pdf"
            outside.write_bytes(b"%PDF-1.4 outside")
            db.execute(
                """INSERT INTO stored_files(
                    file_id, claim_id, filename, object_path, sha256, media_type,
                    classification, text_content, page_count, created_at
                ) VALUES ('file-escape', ?, 'escape.pdf', ?, 'def', 'application/pdf',
                          'bill', '', 1, ?)""",
                (claim_id, str(outside), now),
            )
        db.commit()
    finally:
        db.close()


def test_eval_hook_disabled_and_duplicate_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "eval-off"))
    monkeypatch.setenv("EVAL_HOOK_ENABLED", "false")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "http://testserver")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)

    with TestClient(main.app, base_url="http://testserver") as client:
        root_page = client.get("/")
        index_page = client.get("/index.html")
        assert root_page.status_code == 200
        assert index_page.status_code == 200
        assert "Starr Claims Copilot" in root_page.text
        assert "Starr Claims Copilot" in index_page.text
        assert client.post(
            "/api/eval/claims",
            json={
                "claim_id": "E1",
                "policy_number": "P1",
                "files": ["http://127.0.0.1:8765/a.pdf"],
                "network": True,
            },
        ).status_code == 404
        assert client.get("/api/eval/claims/E1/status").status_code == 404
        assert client.get("/healthz").status_code == 200
        assert client.get("/ops/readiness").status_code == 200


def test_eval_duplicate_claim_returns_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "eval-dup"))
    monkeypatch.setenv("EVAL_HOOK_ENABLED", "true")
    monkeypatch.setenv("EVAL_FILE_BASE_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("EVAL_FILE_ALLOWED_HOSTS", "127.0.0.1")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "http://testserver")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)

    payload = {
        "claim_id": "DUP-1",
        "policy_number": "P-1",
        "files": ["http://127.0.0.1:8765/C1/bill.pdf"],
        "network": True,
    }
    with TestClient(main.app, base_url="http://testserver") as client:
        first = client.post("/api/eval/claims", json=payload)
        assert first.status_code == 202
        second = client.post("/api/eval/claims", json=payload)
        assert second.status_code == 409


def test_workbench_actions_field_correction_and_resubmission(tmp_path, monkeypatch):
    data_dir = tmp_path / "wb"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SOAP_MODE", "mock")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        csrf = admin["csrf_token"]
        _seed_ready_claim("WB-1")
        claim_view = client.get("/workbench/claims/WB-1")
        assert claim_view.status_code == 200
        assert claim_view.json()["narrative"]["generation_source"] == "python_template"
        full_view = client.get("/workbench/claims/WB-1/view")
        assert full_view.status_code == 200
        assert "EXECUTIVE SUMMARY (template-generated)" in full_view.text
        assert "Not scored" in full_view.text
        assert "Decimal" not in full_view.text
        chat = client.post(
            "/workbench/claims/WB-1/chat",
            headers={"X-CSRF-Token": csrf},
            json={"question": "Why is this claim held?", "history": [], "language": "en"},
        )
        assert chat.status_code == 200, chat.text
        assert "WB-1" in chat.json()["answer"]
        invalid_history = client.post(
            "/workbench/claims/WB-1/chat",
            headers={"X-CSRF-Token": csrf},
            json={
                "question": "Why?",
                "history": [{"role": "user", "text": "again"}] * 7,
                "language": "en",
            },
        )
        assert invalid_history.status_code == 422
        oversized_turn = client.post(
            "/workbench/claims/WB-1/chat",
            headers={"X-CSRF-Token": csrf},
            json={
                "question": "Why?",
                "history": [{"role": "assistant", "text": "x" * 2001}],
                "language": "en",
            },
        )
        assert oversized_turn.status_code == 422
        monkeypatch.setattr(
            main,
            "hand_over_to_llm",
            lambda payload: {
                "llm_mode": "injected",
                "payload": payload.as_dict(),
                "llm_result": {
                    "status": "ok",
                    "model": "gpt-4.1-mini",
                    "response": {
                        "executive_summary_en": "LLM summary for WB-1.",
                        "executive_summary_hi": "WB-1 का सारांश।",
                        "notice_en": "Approved for INR 100.00.",
                        "notice_hi": "₹100.00 स्वीकृत।",
                        "clause_explanations": [],
                    },
                },
            },
        )
        generated = client.post(
            "/workbench/claims/WB-1/generate-summary",
            headers={"X-CSRF-Token": csrf},
        )
        assert generated.status_code == 200, generated.text
        assert generated.json()["status"] == "ok"
        llm_claim = client.get("/workbench/claims/WB-1").json()
        assert llm_claim["narrative"]["generation_source"] == "gpt-4.1-mini"
        assert llm_claim["narrative"]["executive"]["paragraphs"] == [
            "LLM summary for WB-1."
        ]
        llm_view = client.get("/workbench/claims/WB-1/view")
        assert "EXECUTIVE SUMMARY (gpt-4.1-mini)" in llm_view.text
        assert "LLM summary for WB-1." in llm_view.text
        assert "LLM Draft Notice (EN / HI)" in llm_view.text

        assert client.post(
            "/workbench/claims/WB-1/actions",
            headers={"X-CSRF-Token": csrf},
            json={"action": "reject"},
        ).status_code == 422

        corrected = client.post(
            "/workbench/claims/WB-1/actions",
            headers={"X-CSRF-Token": csrf},
            json={
                "action": "correct_field",
                "field": "patient_name",
                "value": "Corrected Name",
                "reason": "OCR fix",
            },
        )
        assert corrected.status_code == 200, corrected.text
        detail = client.get("/workbench/claims/WB-1").json()
        assert detail["status"] == "ready"
        assert detail["result"]["fields"]["patient_name"] == "Corrected Name"

        accepted = client.post(
            "/workbench/claims/WB-1/actions",
            headers={"X-CSRF-Token": csrf},
            json={"action": "accept_field", "field": "total_billed"},
        )
        assert accepted.status_code == 200, accepted.text

        resubmit = client.post(
            "/workbench/claims/WB-1/actions",
            headers={"X-CSRF-Token": csrf},
            json={"action": "request_resubmission", "reason": "Missing discharge"},
        )
        assert resubmit.status_code == 200, resubmit.text
        assert client.get("/workbench/claims/WB-1").json()["status"] == (
            "awaiting_resubmission"
        )


def test_workbench_can_set_unknown_network_status_and_reevaluate(tmp_path, monkeypatch):
    data_dir = tmp_path / "wb-network"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)
    monkeypatch.setattr(
        main,
        "_reevaluate_stored_claim",
        lambda claim_id, actor: {"claim_id": claim_id, "status": "ready", "actor": actor},
    )

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        _seed_ready_claim("WB-NETWORK")
        db = database.connect()
        try:
            details = {"policy_context": {"hospital": "Starr City Hospital"}}
            db.execute(
                "UPDATE claims SET details_json = ? WHERE claim_id = ?",
                (json.dumps(details), "WB-NETWORK"),
            )
            db.commit()
        finally:
            db.close()

        page = client.get("/workbench/claims/WB-NETWORK/view")
        assert "Claim type:</strong> Inpatient" in page.text
        assert "Network status:</strong> Unknown" in page.text
        assert "Starr City Hospital" in page.text

        updated = client.post(
            "/workbench/claims/WB-NETWORK/network-status",
            headers={"X-CSRF-Token": admin["csrf_token"]},
            json={"network": False, "reason": "Hospital is not in the network directory"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["status"] == "ready"
        saved = database.claim_record("WB-NETWORK")
        assert saved["network_status"] == 0
        assert saved["network_status_source"] == "officer"
        audit = database.audit_for("WB-NETWORK")
        assert any(event["action"] == "network_status_updated" for event in audit)


def test_workbench_file_path_traversal_blocked(tmp_path, monkeypatch):
    data_dir = tmp_path / "files"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        _login(client, "admin", BOOTSTRAP_PASSWORD)
        _seed_ready_claim("WB-FILE", with_file=True, data_dir=data_dir)

        ok = client.get("/workbench/claims/WB-FILE/files/file-safe")
        assert ok.status_code == 200
        assert ok.content.startswith(b"%PDF-")

        blocked = client.get("/workbench/claims/WB-FILE/files/file-escape")
        assert blocked.status_code == 404
