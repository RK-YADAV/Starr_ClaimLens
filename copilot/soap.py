from __future__ import annotations

import hashlib
import os
import uuid
from decimal import Decimal

from copilot import database


def submit(claim_id: str, decision: str, payable_amount: str | None) -> dict:
    """Local mock core; this does not contact the insurer or authorize payment."""
    if os.getenv("SOAP_MODE", "mock").casefold() != "mock":
        raise RuntimeError("SOAP_EXTERNAL_ADAPTER_NOT_IMPLEMENTED")
    digest = hashlib.sha256(
        f"{claim_id}1{payable_amount or ''}{decision}".encode("utf-8")
    ).hexdigest()
    db = database.connect()
    try:
        existing = db.execute(
            "SELECT * FROM soap_submissions WHERE idempotency_key = ?", (digest,)
        ).fetchone()
        if existing and existing["status"] == "accepted":
            return {**dict(existing), "reused": True}
        if existing:
            return {**dict(existing), "reused": True}
        now = database.utcnow()
        correlation_id = str(uuid.uuid4())
        db.execute(
            """INSERT INTO soap_submissions(
                idempotency_key, claim_id, decision_version, decision, payable_amount,
                status, simulated, correlation_id, response_code, created_at, updated_at
            ) VALUES (?, ?, 1, ?, ?, 'accepted', 1, ?, 'SIMULATED_ACCEPTED', ?, ?)""",
            (
                digest,
                claim_id,
                decision,
                payable_amount,
                correlation_id,
                now,
                now,
            ),
        )
        db.commit()
        return {
            "idempotency_key": digest,
            "claim_id": claim_id,
            "status": "accepted",
            "simulated": True,
            "correlation_id": correlation_id,
            "response_code": "SIMULATED_ACCEPTED",
            "reused": False,
        }
    finally:
        db.close()


def reconcile(claim_id: str) -> dict | None:
    db = database.connect()
    try:
        row = db.execute(
            """SELECT * FROM soap_submissions WHERE claim_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (claim_id,),
        ).fetchone()
        if not row:
            return None
        simulated_core_status = row["decision"]
        matches = row["status"] == "accepted"
        result = {
            "claim_id": claim_id,
            "submission_status": row["status"],
            "core_status": simulated_core_status,
            "matches": matches,
            "simulated": bool(row["simulated"]),
            "correlation_id": row["correlation_id"],
        }
        if not matches:
            database.append_audit(
                claim_id, "system", "core_mismatch", {"simulated": True}
            )
        return result
    finally:
        db.close()
