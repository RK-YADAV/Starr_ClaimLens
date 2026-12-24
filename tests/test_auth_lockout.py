from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from copilot import auth, database
from copilot.main import app


BOOTSTRAP_PASSWORD = "Local-Only-Admin-Password-2026!"


def test_login_lockout_after_repeated_failures(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "lockout"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")

    with TestClient(app, base_url="https://testserver") as client:
        for _ in range(5):
            response = client.post(
                "/auth/login",
                json={"username": "admin", "password": "wrong-password-!!!!"},
            )
            assert response.status_code == 401

        locked = client.post(
            "/auth/login",
            json={"username": "admin", "password": BOOTSTRAP_PASSWORD},
        )
        assert locked.status_code == 429


def test_idle_session_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "idle"))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_PASSWORD", BOOTSTRAP_PASSWORD)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")

    with TestClient(app, base_url="https://testserver") as client:
        login = client.post(
            "/auth/login",
            json={"username": "admin", "password": BOOTSTRAP_PASSWORD},
        )
        assert login.status_code == 200
        assert client.get("/workbench/queue").status_code == 200

        stale = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
        db = database.connect()
        try:
            db.execute("UPDATE sessions SET last_seen_at = ?", (stale,))
            db.commit()
        finally:
            db.close()

        expired = client.get("/workbench/queue")
        assert expired.status_code == 401
        assert expired.json()["detail"] == "session_expired"


def test_create_user_validation_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "users"))
    database.init_db()
    auth.ensure_bootstrap_admin()

    from fastapi import HTTPException

    try:
        auth.create_user("ok-user", "short", "officer")
        assert False, "expected password length error"
    except HTTPException as exc:
        assert exc.status_code == 422

    try:
        auth.create_user("ok-user", "Long-Enough-Password-1!", "not-a-role")
        assert False, "expected role error"
    except HTTPException as exc:
        assert exc.status_code == 422

    auth.create_user("ok-user", "Long-Enough-Password-1!", "officer")
    try:
        auth.create_user("ok-user", "Long-Enough-Password-2!", "officer")
        assert False, "expected duplicate username"
    except HTTPException as exc:
        assert exc.status_code == 409
