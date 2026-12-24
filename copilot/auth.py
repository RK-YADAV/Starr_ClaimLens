from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Cookie, Depends, HTTPException, Request, Response

from copilot import database

ROLES = {"officer", "senior_officer", "operations", "admin"}
SESSION_COOKIE = "starr_session"
SESSION_TTL = timedelta(hours=8)
IDLE_TTL = timedelta(minutes=30)
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_MAX_FAILURES = 5

_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)
_dummy_password_hash = _hasher.hash(secrets.token_urlsafe(32))


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def ensure_bootstrap_admin() -> None:
    """Create the first admin only when an explicit non-default env secret exists."""
    db = database.connect()
    try:
        user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if user_count:
            return
        password = os.getenv("ADMIN_BOOTSTRAP_PASSWORD", "")
        username = os.getenv("ADMIN_USERNAME", "admin").strip()
        if not password:
            return
        if len(password) < 12:
            raise RuntimeError("ADMIN_BOOTSTRAP_PASSWORD must contain at least 12 characters")
        if not username or len(username) > 80:
            raise RuntimeError("ADMIN_USERNAME must be 1 to 80 characters")
        db.execute(
            """INSERT INTO users(username, password_hash, role, active, created_at)
               VALUES (?, ?, 'admin', 1, ?)""",
            (username, _hasher.hash(password), database.utcnow()),
        )
        db.commit()
    finally:
        db.close()


def create_user(username: str, password: str, role: str) -> None:
    username = username.strip()
    if not username or len(username) > 80:
        raise HTTPException(422, "invalid_username")
    if role not in ROLES:
        raise HTTPException(422, "invalid_role")
    if len(password) < 12:
        raise HTTPException(422, "password_must_be_at_least_12_characters")
    db = database.connect()
    try:
        db.execute(
            """INSERT INTO users(username, password_hash, role, active, created_at)
               VALUES (?, ?, ?, 1, ?)""",
            (username, _hasher.hash(password), role, database.utcnow()),
        )
        db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "username_already_exists") from exc
    finally:
        db.close()


def _login_key(request: Request, username: str) -> str:
    client = request.client.host if request.client else "unknown"
    return _digest(f"{client.casefold()}:{username.strip().casefold()}")


def _client_login_key(request: Request) -> str:
    client = request.client.host if request.client else "unknown"
    return _digest(f"client:{client.casefold()}")


def _login_locked(login_keys: tuple[str, ...]) -> bool:
    cutoff = _iso(datetime.now(timezone.utc) - LOGIN_WINDOW)
    db = database.connect()
    try:
        for login_key in login_keys:
            failures = db.execute(
                """SELECT COUNT(*) FROM login_attempts
                   WHERE login_key = ? AND succeeded = 0 AND attempted_at >= ?""",
                (login_key, cutoff),
            ).fetchone()[0]
            if failures >= LOGIN_MAX_FAILURES:
                return True
        return False
    finally:
        db.close()


def authenticate(username: str, password: str, request: Request) -> dict[str, Any]:
    login_key = _login_key(request, username)
    client_key = _client_login_key(request)
    if _login_locked((login_key, client_key)):
        raise HTTPException(429, "login_temporarily_locked")
    db = database.connect()
    try:
        user = db.execute(
            "SELECT username, password_hash, role, active FROM users WHERE username = ?",
            (username.strip(),),
        ).fetchone()
        verified = False
        if user and user["active"]:
            try:
                verified = _hasher.verify(user["password_hash"], password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                verified = False
        else:
            try:
                _hasher.verify(_dummy_password_hash, password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                pass
        now_text = database.utcnow()
        attempts = [(login_key, int(verified), now_text)]
        if not verified:
            attempts.append((client_key, 0, now_text))
        db.executemany(
            """INSERT INTO login_attempts(login_key, succeeded, attempted_at)
               VALUES (?, ?, ?)""",
            attempts,
        )
        db.execute(
            "DELETE FROM login_attempts WHERE attempted_at < ?",
            (_iso(datetime.now(timezone.utc) - timedelta(days=1)),),
        )
        db.commit()
        if not verified or not user:
            raise HTTPException(401, "invalid_username_or_password")
        return {"username": user["username"], "role": user["role"]}
    finally:
        db.close()


def set_session(response: Response, username: str) -> str:
    raw_token = secrets.token_urlsafe(32)
    raw_csrf = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + SESSION_TTL
    db = database.connect()
    try:
        db.execute(
            "DELETE FROM sessions WHERE username = ? OR expires_at <= ?",
            (username, _iso(now)),
        )
        db.execute(
            """INSERT INTO sessions(
                token_hash, csrf_hash, username, created_at, expires_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (_digest(raw_token), _digest(raw_csrf), username, _iso(now), _iso(expires), _iso(now)),
        )
        db.commit()
    finally:
        db.close()
    secure = os.getenv("SESSION_COOKIE_SECURE", "true").strip().casefold() == "true"
    response.set_cookie(
        key=SESSION_COOKIE,
        value=raw_token,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
        max_age=int(SESSION_TTL.total_seconds()),
    )
    return raw_csrf


def destroy_session(response: Response, raw_token: str | None) -> None:
    if raw_token:
        db = database.connect()
        try:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_digest(raw_token),))
            db.commit()
        finally:
            db.close()
    response.delete_cookie(
        key=SESSION_COOKIE,
        path="/",
        secure=os.getenv("SESSION_COOKIE_SECURE", "true").strip().casefold() == "true",
        httponly=True,
        samesite="strict",
    )


def current_user(
    starr_session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
) -> dict[str, str]:
    if not starr_session:
        raise HTTPException(401, "authentication_required")
    token_hash = _digest(starr_session)
    now = datetime.now(timezone.utc)
    db = database.connect()
    try:
        row = db.execute(
            """SELECT s.csrf_hash, s.username, s.created_at, s.expires_at,
                      s.last_seen_at, u.role, u.active
               FROM sessions s JOIN users u ON u.username = s.username
               WHERE s.token_hash = ?""",
            (token_hash,),
        ).fetchone()
        if not row or not row["active"]:
            raise HTTPException(401, "invalid_session")
        created = datetime.fromisoformat(row["created_at"])
        expires = datetime.fromisoformat(row["expires_at"])
        last_seen = datetime.fromisoformat(row["last_seen_at"])
        if now >= expires or now - last_seen >= IDLE_TTL:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
            raise HTTPException(401, "session_expired")
        db.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
            (_iso(now), token_hash),
        )
        db.commit()
        return {
            "username": row["username"],
            "role": row["role"],
            "token_hash": token_hash,
            "csrf_hash": row["csrf_hash"],
            "created_at": _iso(created),
            "expires_at": _iso(expires),
        }
    finally:
        db.close()


def require_roles(*allowed_roles: str):
    def dependency(
        user: dict[str, str] = Depends(current_user),
    ) -> dict[str, str]:
        if user["role"] not in allowed_roles:
            raise HTTPException(403, "insufficient_role")
        return user

    return dependency


def require_csrf(request: Request, user: dict[str, str], csrf_token: str | None) -> None:
    if not csrf_token or not hmac.compare_digest(_digest(csrf_token), user["csrf_hash"]):
        raise HTTPException(403, "csrf_validation_failed")
    origin = request.headers.get("origin")
    if origin:
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if not hmac.compare_digest(origin.rstrip("/"), expected.rstrip("/")):
            raise HTTPException(403, "csrf_origin_invalid")
