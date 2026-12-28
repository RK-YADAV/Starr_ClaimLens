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
        db.execute(
            """INSERT OR REPLACE INTO core_policies(
                policy_number, lookup_status, sum_insured, start_date, policy_status,
                simulated, correlation_id, fetched_at, source_fingerprint
            ) VALUES ('TEST-POLICY', 'found', '500000', '2020-01-01', 'ACTIVE', 1, 'test', ?, 'test')""",
            (now,),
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
        assert root_page.status_code == 200
        assert root_page.json()["service"] == "ClaimLens API"
        assert client.get("/docs").status_code == 200
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        schema_body = schema.json()
        assert schema_body["info"]["title"] == "Starr Health Claims Copilot"
        assert "/workbench/claims/{claim_id}/reevaluate" in schema_body["paths"]
        assert "Workbench" in schema_body["paths"]["/workbench/claims/{claim_id}/reevaluate"]["post"]["tags"]
        assert client.get("/redoc").status_code == 200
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
        assert claim_view.json()["narrative"]["executive"]["paragraphs"]
        assert "Decimal" not in claim_view.text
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
        assert llm_claim["narrative"]["notice"]["en"]["paragraphs"]
        assert llm_claim["narrative"]["notice"]["hi"]["paragraphs"]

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
        page = client.get("/workbench/claims/WB-NETWORK").json()
        assert page["details"]["policy_context"]["hospital"] == "Starr City Hospital"
        assert page["details"]["policy_context"].get("network_status") is None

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


def test_approval_is_idempotent_and_locks_claim_after_possible_payment(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "approval-lock"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SOAP_MODE", "mock")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)
    monkeypatch.setattr(main.soap, "start_integration", lambda: None)
    monkeypatch.setattr(main.soap, "stop_integration", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        _seed_ready_claim("WB-APPROVAL")
        headers = {"X-CSRF-Token": admin["csrf_token"]}
        first = client.post("/workbench/claims/WB-APPROVAL/actions", headers=headers, json={"action": "approve"})
        assert first.status_code == 200, first.text
        repeated = client.post("/workbench/claims/WB-APPROVAL/actions", headers=headers, json={"action": "approve"})
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["submission"]["idempotency_key"] == first.json()["submission"]["idempotency_key"]

        changed = client.post("/workbench/claims/WB-APPROVAL/actions", headers=headers, json={"action": "approve", "payable_amount": "50.00"})
        assert changed.status_code == 409
        new_file = client.post(
            "/workbench/claims/WB-APPROVAL/files/upload",
            headers=headers,
            files=[("files", ("new.pdf", b"%PDF-1.4 new evidence", "application/pdf"))],
        )
        assert new_file.status_code == 409
        reevaluated = client.post("/workbench/claims/WB-APPROVAL/reevaluate", headers=headers)
        assert reevaluated.status_code == 409
        policy_update = client.post("/workbench/claims/WB-APPROVAL/policy", headers=headers, data={"policy_number": "P2"})
        assert policy_update.status_code == 409
        rejected = client.post("/workbench/claims/WB-APPROVAL/actions", headers=headers, json={"action": "reject", "reason": "Senior review"})
        assert rejected.status_code == 200
        audit = database.audit_for("WB-APPROVAL")
        assert any(event["action"] == "payment_not_recalled_after_core_submission" for event in audit)
        assert audit[-2]["payload"].get("payment_not_recalled") is True


def test_senior_override_to_approve_reaches_core_and_refused_submission_allows_correction(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "approval-override"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SOAP_MODE", "mock")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)
    monkeypatch.setattr(main.soap, "start_integration", lambda: None)
    monkeypatch.setattr(main.soap, "stop_integration", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        _seed_ready_claim("WB-OVERRIDE")
        db = database.connect()
        try:
            result = json.loads(db.execute("SELECT result_json FROM claims WHERE claim_id='WB-OVERRIDE'").fetchone()[0])
            result["decision"] = "reject"
            result["payable_amount"] = "0.00"
            db.execute("UPDATE claims SET result_json=? WHERE claim_id='WB-OVERRIDE'", (json.dumps(result),))
            db.execute(
                "INSERT INTO soap_submissions(idempotency_key,claim_id,decision_version,decision,payable_amount,status,simulated,correlation_id,response_code,created_at,updated_at) VALUES ('refused-key','WB-OVERRIDE',1,'approve','80.00','rejected',0,'corr','INVALID_REQUEST',?,?)",
                (database.utcnow(), database.utcnow()),
            )
            db.commit()
        finally:
            db.close()
        response = client.post(
            "/workbench/claims/WB-OVERRIDE/actions",
            headers={"X-CSRF-Token": admin["csrf_token"]},
            json={"action": "override", "decision": "approve", "payable_amount": "90.00", "reason": "Corrected after core refusal"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["submission"]["status"] == "accepted"
        db = database.connect()
        try:
            rows = db.execute("SELECT decision,payable_amount FROM soap_submissions WHERE claim_id='WB-OVERRIDE' ORDER BY rowid").fetchall()
        finally:
            db.close()
        assert [(row["decision"], row["payable_amount"]) for row in rows][-1] == ("approve", "90.00")


def test_approval_rechecks_policy_year_balance_including_other_pending_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "approval-balance"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SOAP_MODE", "mock")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)
    monkeypatch.setattr(main.soap, "start_integration", lambda: None)
    monkeypatch.setattr(main.soap, "stop_integration", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        _seed_ready_claim("WB-BALANCE")
        db = database.connect()
        try:
            now = database.utcnow()
            other = {"decision": "approve", "payable_amount": "499950.00", "fields": {"admission_date": "2026-06-01"}}
            db.execute(
                "INSERT INTO claims(claim_id,policy_number,file_urls,status,result_json,created_at,updated_at) VALUES ('OTHER-PENDING','TEST-POLICY','[]','decided',?,?,?)",
                (json.dumps(other), now, now),
            )
            db.execute(
                "INSERT INTO soap_submissions(idempotency_key,claim_id,decision_version,decision,payable_amount,status,simulated,correlation_id,created_at,updated_at) VALUES ('other-pending-key','OTHER-PENDING',1,'approve','499950.00','pending',0,'corr',?,?)",
                (now, now),
            )
            db.commit()
        finally:
            db.close()
        response = client.post(
            "/workbench/claims/WB-BALANCE/actions",
            headers={"X-CSRF-Token": admin["csrf_token"]},
            json={"action": "approve"},
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "payable_exceeds_remaining_sum_insured"
        db = database.connect()
        try:
            assert db.execute("SELECT COUNT(*) FROM soap_submissions WHERE claim_id='WB-BALANCE'").fetchone()[0] == 0
        finally:
            db.close()


def test_policy_pdf_upload_never_overwrites_different_content(tmp_path, monkeypatch):
    data_dir = tmp_path / "policy-upload-data"
    fake_repo = tmp_path / "repo"
    policy_dir = fake_repo / "policies"
    policy_dir.mkdir(parents=True)
    existing = policy_dir / "version.pdf"
    existing.write_bytes(b"%PDF-1.4 original")
    monkeypatch.setattr(main, "__file__", str(fake_repo / "copilot" / "main.py"))
    monkeypatch.setenv("POLICIES_DIR", str(policy_dir))
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setattr(main, "start_worker", lambda: None)
    monkeypatch.setattr(main, "stop_worker", lambda: None)
    monkeypatch.setattr(main.soap, "start_integration", lambda: None)
    monkeypatch.setattr(main.soap, "stop_integration", lambda: None)

    with TestClient(main.app, base_url="https://testserver") as client:
        admin = _login(client, "admin", BOOTSTRAP_PASSWORD)
        headers = {"X-CSRF-Token": admin["csrf_token"]}
        conflict = client.post(
            "/workbench/policies/upload",
            headers=headers,
            files={"file": ("version.pdf", b"%PDF-1.4 replacement", "application/pdf")},
        )
        assert conflict.status_code == 409
        assert existing.read_bytes() == b"%PDF-1.4 original"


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
