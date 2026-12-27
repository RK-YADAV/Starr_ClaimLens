from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from copilot import database
from copilot.main import app


BOOTSTRAP_PASSWORD = "Local-Only-Admin-Password-2026!"


def _insert_ready_claim(claim_id: str = "AUTH-CLAIM-1") -> None:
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
    }
    db = database.connect()
    try:
        db.execute(
            """INSERT INTO claims(
                claim_id, policy_number, file_urls, status, result_json, details_json,
                created_at, updated_at, recommendation_at
            ) VALUES (?, 'TEST-POLICY', '[]', 'ready', ?, '{}', ?, ?, ?)""",
            (claim_id, json.dumps(result), now, now, now),
        )
        db.execute(
            """INSERT OR REPLACE INTO core_policies(
                policy_number, lookup_status, sum_insured, start_date, simulated,
                correlation_id, fetched_at, source_fingerprint
            ) VALUES ('TEST-POLICY', 'found', '100000.00', '2020-01-01', 1, 'test', ?, 'test')""",
            (now,),
        )
        db.commit()
    finally:
        db.close()


def _login(client: TestClient, username: str, password: str) -> dict:
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    cookie = response.headers["set-cookie"].casefold()
    assert "httponly" in cookie
    assert "secure" in cookie
    assert "samesite=strict" in cookie
    return data


def test_workbench_auth_roles_csrf_and_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "auth-db"))
    monkeypatch.setenv("ADMIN_USERNAME", "first-admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    monkeypatch.setenv("SOAP_MODE", "mock")

    with TestClient(app, base_url="https://testserver") as client:
        unauthenticated = client.get("/workbench/queue", headers={"X-Role": "admin"})
        assert unauthenticated.status_code == 401
        assert client.get("/workbench/metrics", headers={"X-Role": "admin"}).status_code == 401
        assert client.get("/api/claims", headers={"X-Role": "admin"}).status_code == 401
        assert client.get(
            "/workbench/claims/AUTH-CLAIM-1",
            headers={"X-Actor": "attacker", "X-Role": "senior_officer"},
        ).status_code == 401
        assert client.get(
            "/workbench/claims/AUTH-CLAIM-1/reconciliation",
            headers={"X-Role": "admin"},
        ).status_code == 401
        assert client.get(
            "/workbench/claims/AUTH-CLAIM-1/view",
            headers={"X-Role": "admin"},
        ).status_code == 401
        assert client.get(
            "/workbench/claims/AUTH-CLAIM-1/files/not-a-file",
            headers={"X-Role": "admin"},
        ).status_code == 401

        admin = _login(client, "first-admin", BOOTSTRAP_PASSWORD)
        db = database.connect()
        try:
            row = db.execute(
                "SELECT password_hash FROM users WHERE username = 'first-admin'"
            ).fetchone()
            assert row["password_hash"].startswith("$argon2id$")
            assert BOOTSTRAP_PASSWORD not in row["password_hash"]
        finally:
            db.close()

        csrf = admin["csrf_token"]
        for username, role in (("regular-officer", "officer"), ("senior-reviewer", "senior_officer")):
            created = client.post(
                "/auth/users",
                headers={"X-CSRF-Token": csrf},
                json={
                    "username": username,
                    "password": f"Unique-{username}-Password-2026!",
                    "role": role,
                },
            )
            assert created.status_code == 201, created.text

        db = database.connect()
        try:
            sessions = db.execute("SELECT token_hash FROM sessions").fetchall()
            assert all(len(item["token_hash"]) == 64 for item in sessions)
            assert client.cookies.get("starr_session")
            raw_token = client.cookies.get("starr_session")
            assert all(item["token_hash"] != raw_token for item in sessions)
        finally:
            db.close()

        assert client.post("/auth/logout", headers={"X-CSRF-Token": "forged"}).status_code == 403
        assert client.post(
            "/auth/logout", headers={"X-CSRF-Token": csrf}
        ).status_code == 200
        assert client.get("/workbench/queue").status_code == 401

        officer_password = "Unique-regular-officer-Password-2026!"
        officer = _login(client, "regular-officer", officer_password)
        assert client.get("/workbench/queue").status_code == 200
        _insert_ready_claim()
        forged_override = client.post(
            "/workbench/claims/AUTH-CLAIM-1/actions",
            headers={
                "X-CSRF-Token": officer["csrf_token"],
                "X-Role": "senior_officer",
                "X-Actor": "forged-senior",
            },
            json={
                "action": "override",
                "decision": "reject",
                "reason": "Officer should not override",
            },
        )
        assert forged_override.status_code == 403
        assert client.post(
            "/workbench/claims/AUTH-CLAIM-1/actions",
            json={"action": "query"},
        ).status_code == 403
        approved = client.post(
            "/workbench/claims/AUTH-CLAIM-1/actions",
            headers={"X-CSRF-Token": officer["csrf_token"]},
            json={"action": "approve"},
        )
        assert approved.status_code == 200, approved.text
        audit = client.get("/workbench/claims/AUTH-CLAIM-1").json()["audit"]
        assert any(event["actor"] == "regular-officer" and event["action"] == "approve" for event in audit)

        assert client.post("/auth/logout", headers={"X-CSRF-Token": officer["csrf_token"]}).status_code == 200
        senior = _login(client, "senior-reviewer", "Unique-senior-reviewer-Password-2026!")
        override = client.post(
            "/workbench/claims/AUTH-CLAIM-1/actions",
            headers={"X-CSRF-Token": senior["csrf_token"]},
            json={
                "action": "override",
                "decision": "reject",
                "reason": "Senior review decision",
            },
        )
        assert override.status_code == 200, override.text


def test_bootstrap_does_not_create_default_or_empty_password(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "no-bootstrap"))
    monkeypatch.delenv("ADMIN_BOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    with TestClient(app, base_url="https://testserver") as client:
        assert client.post(
            "/auth/login", json={"username": "admin", "password": ""}
        ).status_code == 422
        assert client.post(
            "/auth/login", json={"username": "admin", "password": "admin"}
        ).status_code == 401
        db = database.connect()
        try:
            assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        finally:
            db.close()
