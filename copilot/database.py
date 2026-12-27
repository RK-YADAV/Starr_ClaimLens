from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_schema_lock = threading.Lock()


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def database_path() -> Path:
    root = Path(os.getenv("DATA_DIR", "data")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root / "claims.sqlite3"


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(database_path(), timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 20000")
    return db


def init_db() -> None:
    with _schema_lock:
        db = connect()
        try:
            db.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    policy_number TEXT NOT NULL,
                    file_urls TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    details_json TEXT,
                    error_code TEXT,
                    network_status INTEGER,
                    network_status_source TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    recommendation_at TEXT
                );
                CREATE TABLE IF NOT EXISTS stored_files (
                    file_id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL REFERENCES claims(claim_id),
                    filename TEXT NOT NULL,
                    object_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    text_content TEXT NOT NULL,
                    page_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(claim_id, sha256)
                );
                CREATE TABLE IF NOT EXISTS stage_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    claim_id TEXT NOT NULL,
                    file_sha256 TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    stage_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    UNIQUE(claim_id, file_sha256, stage, stage_version)
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    claim_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS audit_no_update
                    BEFORE UPDATE ON audit_events
                    BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS audit_no_delete
                    BEFORE DELETE ON audit_events
                    BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
                CREATE TABLE IF NOT EXISTS claim_trace_spans (
                    span_id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    parent_span_id TEXT,
                    name TEXT NOT NULL,
                    start_time_ns INTEGER NOT NULL,
                    end_time_ns INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    attributes_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS claim_trace_order
                    ON claim_trace_spans(claim_id, start_time_ns);
                CREATE TABLE IF NOT EXISTS claim_trace_context (
                    claim_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    span_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS soap_submissions (
                    idempotency_key TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL,
                    decision_version INTEGER NOT NULL,
                    decision TEXT NOT NULL,
                    payable_amount TEXT,
                    status TEXT NOT NULL,
                    simulated INTEGER NOT NULL,
                    correlation_id TEXT NOT NULL,
                    response_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (
                        role IN ('officer', 'senior_officer', 'operations', 'admin')
                    ),
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    csrf_hash TEXT NOT NULL,
                    username TEXT NOT NULL REFERENCES users(username),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
                CREATE TABLE IF NOT EXISTS login_attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    login_key TEXT NOT NULL,
                    succeeded INTEGER NOT NULL,
                    attempted_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS login_attempts_recent
                    ON login_attempts(login_key, attempted_at);
                CREATE INDEX IF NOT EXISTS claims_status_created
                    ON claims(status, created_at);
                CREATE INDEX IF NOT EXISTS stored_files_sha256
                    ON stored_files(sha256);
                CREATE TABLE IF NOT EXISTS bill_fingerprints (
                    claim_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    bill_no TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (claim_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS bill_fingerprints_fp
                    ON bill_fingerprints(fingerprint);
                CREATE TABLE IF NOT EXISTS core_policies (
                    policy_number TEXT PRIMARY KEY,
                    lookup_status TEXT NOT NULL,
                    plan_name TEXT,
                    member_name TEXT,
                    member_dob TEXT,
                    sum_insured TEXT,
                    start_date TEXT,
                    end_date TEXT,
                    policy_status TEXT,
                    simulated INTEGER NOT NULL DEFAULT 0,
                    correlation_id TEXT,
                    fetched_at TEXT NOT NULL
                );
                """
            )
            # Additive migrations for soap_submissions outbox/reconciliation columns
            existing_cols = {
                row[1]
                for row in db.execute("PRAGMA table_info(soap_submissions)").fetchall()
            }
            claim_cols = {
                row[1] for row in db.execute("PRAGMA table_info(claims)").fetchall()
            }
            for col_name, col_type in (
                ("network_status", "INTEGER"),
                ("network_status_source", "TEXT"),
            ):
                if col_name not in claim_cols:
                    db.execute(f"ALTER TABLE claims ADD COLUMN {col_name} {col_type}")
            for col_name, col_type in (
                ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("next_attempt_at", "TEXT"),
                ("last_error", "TEXT"),
                ("core_reference", "TEXT"),
                ("core_status", "TEXT"),
                ("core_payable", "TEXT"),
                ("reconciled_at", "TEXT"),
                ("discrepancy", "TEXT"),
            ):
                if col_name not in existing_cols:
                    db.execute(
                        f"ALTER TABLE soap_submissions ADD COLUMN {col_name} {col_type}"
                    )
            core_cols = {row[1] for row in db.execute("PRAGMA table_info(core_policies)").fetchall()}
            for col_name, col_type in (("error_code", "TEXT"), ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("next_attempt_at", "TEXT"), ("source_fingerprint", "TEXT"), ("member_age", "INTEGER"), ("member_gender", "TEXT")):
                if col_name not in core_cols:
                    db.execute(f"ALTER TABLE core_policies ADD COLUMN {col_name} {col_type}")
            # Resume interrupted work after a process restart.
            db.execute(
                """UPDATE claims SET status = 'queued', updated_at = ?
                   WHERE status = 'processing'""",
                (utcnow(),),
            )
            db.commit()
        finally:
            db.close()


def append_audit(
    claim_id: str, actor: str, action: str, payload: dict[str, Any]
) -> None:
    db = connect()
    try:
        db.execute(
            """INSERT INTO audit_events(claim_id, actor, action, payload_json, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (claim_id, actor, action, json.dumps(payload, default=str), utcnow()),
        )
        db.commit()
    finally:
        db.close()


def claim_record(claim_id: str) -> dict[str, Any] | None:
    db = connect()
    try:
        row = db.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def audit_for(claim_id: str) -> list[dict[str, Any]]:
    db = connect()
    try:
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])}
            for row in db.execute(
                "SELECT * FROM audit_events WHERE claim_id = ? ORDER BY event_id",
                (claim_id,),
            )
        ]
    finally:
        db.close()


def trace_for(claim_id: str) -> list[dict[str, Any]]:
    db = connect()
    try:
        return [
            {
                **{key: row[key] for key in (
                    "span_id", "trace_id", "parent_span_id", "name",
                    "start_time_ns", "end_time_ns", "status",
                )},
                "attributes": json.loads(row["attributes_json"]),
            }
            for row in db.execute(
                """SELECT span_id, trace_id, parent_span_id, name,
                          start_time_ns, end_time_ns, status, attributes_json
                   FROM claim_trace_spans WHERE claim_id = ?
                   ORDER BY start_time_ns, end_time_ns""",
                (claim_id,),
            )
        ]
    finally:
        db.close()
