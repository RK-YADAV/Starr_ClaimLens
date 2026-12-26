from __future__ import annotations

import hashlib
import logging
import os
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx

from copilot import database

try:
    from defusedxml import ElementTree as SafeET  # type: ignore[import-not-found]
except ImportError:
    from xml.etree import ElementTree as SafeET

logger = logging.getLogger(__name__)

_NS = "urn:starr:core:v1"
_SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
_integration_stop = threading.Event()
_integration_thread: threading.Thread | None = None

_TERMINAL_CORE_STATUSES = {"APPROVED", "REJECTED", "HELD", "PAID"}
_NON_RETRYABLE_FAULTS = {"AUTH_FAILED", "VALIDATION_FAILED", "IDEMPOTENCY_CONFLICT", "POLICY_NOT_FOUND", "CLAIM_NOT_FOUND"}


class SoapFaultError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def _envelope(body_xml: str, correlation_id: str, session_token: str | None = None) -> str:
    tok_xml = f"<core:SessionToken>{xml_escape(session_token)}</core:SessionToken>" if session_token else ""
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{_SOAP_ENV}" xmlns:core="{_NS}">'
        f"<soapenv:Header>"
        f"<core:CorrelationId>{xml_escape(correlation_id)}</core:CorrelationId>"
        f"{tok_xml}"
        f"</soapenv:Header>"
        f"<soapenv:Body>{body_xml}</soapenv:Body>"
        f"</soapenv:Envelope>"
    )


def _find_text(elem: Any, tag_suffix: str) -> str | None:
    for node in elem.iter():
        if node.tag == tag_suffix or node.tag.endswith("}" + tag_suffix):
            return (node.text or "").strip()
    return None


class CoreClient:
    def __init__(
        self,
        endpoint: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout_seconds: float | None = None,
        max_attempts: int | None = None,
        backoff_seconds: float | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.endpoint = endpoint or os.getenv("SOAP_ENDPOINT", "http://127.0.0.1:8081/soap")
        self.username = username if username is not None else os.getenv("SOAP_USERNAME", "")
        self.password = password if password is not None else os.getenv("SOAP_PASSWORD", "")
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else float(os.getenv("SOAP_TIMEOUT_SECONDS", "15"))
        self.max_attempts = max_attempts if max_attempts is not None else int(os.getenv("SOAP_MAX_ATTEMPTS", "3"))
        self.backoff_seconds = backoff_seconds if backoff_seconds is not None else float(os.getenv("SOAP_BACKOFF_SECONDS", "0.5"))
        self._client = http_client
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._lock = threading.Lock()

    def _post(self, operation: str, xml_body: str, correlation_id: str, session_token: str | None = None) -> Any:
        payload = _envelope(xml_body, correlation_id, session_token)
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{_NS}#{operation}"'}
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        own = self._client is None
        try:
            last_exc: Exception | None = None
            for attempt in range(1, self.max_attempts + 1):
                t0 = time.monotonic()
                status_code = None
                try:
                    resp = client.post(self.endpoint, content=payload.encode("utf-8"), headers=headers)
                    status_code = resp.status_code
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    logger.info("soap op=%s corr=%s status=%s ms=%d", operation, correlation_id, status_code, elapsed_ms)
                    if status_code in (502, 503, 504):
                        last_exc = SoapFaultError(f"HTTP_{status_code}", "Transient HTTP error")
                    else:
                        root = SafeET.fromstring(resp.text)
                        fault_code = _find_text(root, "ErrorCode")
                        if status_code >= 500 or fault_code:
                            code = fault_code or "SOAP_FAULT"
                            msg = _find_text(root, "faultstring") or ""
                            if code in _NON_RETRYABLE_FAULTS:
                                raise SoapFaultError(code, msg)
                            if code in ("SESSION_EXPIRED", "INVALID_SESSION"):
                                raise SoapFaultError(code, msg)
                            last_exc = SoapFaultError(code, msg)
                        else:
                            return root
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    logger.info("soap op=%s corr=%s status=ERR ms=%d", operation, correlation_id, elapsed_ms)
                    last_exc = exc
                if attempt < self.max_attempts:
                    delay = self.backoff_seconds * (2 ** (attempt - 1)) + random.uniform(0, 0.1)
                    time.sleep(delay)
            raise last_exc or RuntimeError("SOAP_REQUEST_FAILED")
        finally:
            if own:
                client.close()

    def _ensure_session(self, force: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            if not force and self._token and now < self._token_expires_at - 10:
                return self._token
            corr = str(uuid.uuid4())
            body = (
                f"<core:Login>"
                f"<core:Username>{xml_escape(self.username)}</core:Username>"
                f"<core:Password>{xml_escape(self.password)}</core:Password>"
                f"</core:Login>"
            )
            root = self._post("Login", body, corr, session_token=None)
            tok = _find_text(root, "SessionToken")
            ttl = float(_find_text(root, "ExpiresInSeconds") or "120")
            if not tok:
                raise SoapFaultError("AUTH_FAILED", "No session token returned")
            self._token = tok
            self._token_expires_at = time.monotonic() + ttl
            return tok

    def _call_authed(self, operation: str, body_xml: str, correlation_id: str | None = None) -> Any:
        corr = correlation_id or str(uuid.uuid4())
        tok = self._ensure_session(force=False)
        try:
            return self._post(operation, body_xml, corr, session_token=tok)
        except SoapFaultError as exc:
            if exc.code in ("SESSION_EXPIRED", "INVALID_SESSION"):
                tok = self._ensure_session(force=True)
                return self._post(operation, body_xml, corr, session_token=tok)
            raise

    def submit_decision(
        self,
        claim_id: str,
        policy_number: str,
        decision_version: int,
        decision: str,
        payable_amount: str | None,
        idempotency_key: str,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        body = (
            f"<core:SubmitClaimDecision>"
            f"<core:ClaimId>{xml_escape(claim_id)}</core:ClaimId>"
            f"<core:PolicyNumber>{xml_escape(policy_number)}</core:PolicyNumber>"
            f"<core:DecisionVersion>{decision_version}</core:DecisionVersion>"
            f"<core:Decision>{xml_escape(decision)}</core:Decision>"
            f"<core:PayableAmount>{xml_escape(payable_amount or '0.00')}</core:PayableAmount>"
            f"<core:IdempotencyKey>{xml_escape(idempotency_key)}</core:IdempotencyKey>"
            f"</core:SubmitClaimDecision>"
        )
        root = self._call_authed("SubmitClaimDecision", body, correlation_id=correlation_id)
        return {
            "core_reference": _find_text(root, "CoreReference"),
            "duplicate": (_find_text(root, "Duplicate") or "false").casefold() == "true",
            "status": _find_text(root, "Status") or "RECEIVED",
        }

    def claim_status(self, claim_id: str, correlation_id: str | None = None) -> dict[str, Any]:
        body = f"<core:GetClaimStatus><core:ClaimId>{xml_escape(claim_id)}</core:ClaimId></core:GetClaimStatus>"
        root = self._call_authed("GetClaimStatus", body, correlation_id=correlation_id)
        return {
            "claim_id": claim_id,
            "core_status": _find_text(root, "Status"),
            "core_payable": _find_text(root, "PayableAmount"),
            "reason": _find_text(root, "Reason"),
        }

    def get_policy(self, policy_number: str, correlation_id: str | None = None) -> dict[str, Any]:
        body = f"<core:GetPolicy><core:PolicyNumber>{xml_escape(policy_number)}</core:PolicyNumber></core:GetPolicy>"
        root = self._call_authed("GetPolicy", body, correlation_id=correlation_id)
        return {
            "policy_number": _find_text(root, "PolicyNumber") or policy_number,
            "plan_name": _find_text(root, "PlanName"),
            "member_name": _find_text(root, "MemberName"),
            "member_dob": _find_text(root, "MemberDob"),
            "sum_insured": _find_text(root, "SumInsured"),
            "start_date": _find_text(root, "StartDate") or None,
            "end_date": _find_text(root, "EndDate") or None,
            "policy_status": _find_text(root, "Status") or "ACTIVE",
        }


def _soap_mode() -> str:
    mode = os.getenv("SOAP_MODE", "mock").strip().casefold()
    if mode not in {"mock", "http"}:
        raise RuntimeError("SOAP_MODE_UNSUPPORTED")
    return mode


def submit(claim_id: str, decision: str, payable_amount: str | None) -> dict[str, Any]:
    """Submit a claim decision either to the local mock or the HTTP outbox."""
    mode = _soap_mode()
    db = database.connect()
    try:
        latest = db.execute(
            "SELECT * FROM soap_submissions WHERE claim_id = ? ORDER BY decision_version DESC, created_at DESC LIMIT 1",
            (claim_id,),
        ).fetchone()
        if latest and latest["decision"] == decision and (latest["payable_amount"] or "") == (payable_amount or ""):
            return {**dict(latest), "reused": True}
        version = (int(latest["decision_version"]) + 1) if latest else 1
        idem = hashlib.sha256(f"{claim_id}:v{version}".encode("utf-8")).hexdigest()
        now = database.utcnow()
        corr = str(uuid.uuid4())
        if mode == "mock":
            # Keep deterministic legacy hash for existing mock tests if v1
            legacy_key = hashlib.sha256(
                f"{claim_id}1{payable_amount or ''}{decision}".encode("utf-8")
            ).hexdigest()
            existing = db.execute(
                "SELECT * FROM soap_submissions WHERE idempotency_key = ?", (legacy_key,)
            ).fetchone()
            if existing:
                return {**dict(existing), "reused": True}
            db.execute(
                """INSERT INTO soap_submissions(
                    idempotency_key, claim_id, decision_version, decision, payable_amount,
                    status, simulated, correlation_id, response_code, created_at, updated_at
                ) VALUES (?, ?, 1, ?, ?, 'accepted', 1, ?, 'SIMULATED_ACCEPTED', ?, ?)""",
                (legacy_key, claim_id, decision, payable_amount, corr, now, now),
            )
            db.commit()
            return {
                "idempotency_key": legacy_key,
                "claim_id": claim_id,
                "status": "accepted",
                "simulated": True,
                "correlation_id": corr,
                "response_code": "SIMULATED_ACCEPTED",
                "reused": False,
            }
        # HTTP mode: enqueue in outbox and return immediately
        sim = 1 if os.getenv("SOAP_SIMULATED_CORE", "false").casefold() in {"1", "true", "yes"} else 0
        db.execute(
            """INSERT INTO soap_submissions(
                idempotency_key, claim_id, decision_version, decision, payable_amount,
                status, simulated, correlation_id, response_code, attempts, next_attempt_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL, 0, ?, ?, ?)""",
            (idem, claim_id, version, decision, payable_amount, sim, corr, now, now, now),
        )
        db.commit()
        return {
            "idempotency_key": idem,
            "claim_id": claim_id,
            "decision_version": version,
            "status": "pending",
            "simulated": bool(sim),
            "correlation_id": corr,
            "reused": False,
        }
    finally:
        db.close()


def deliver_pending(client: CoreClient | None = None) -> int:
    cli = client or CoreClient()
    now = database.utcnow()
    db = database.connect()
    try:
        rows = db.execute(
            """SELECT s.*, c.policy_number FROM soap_submissions s
               JOIN claims c ON c.claim_id = s.claim_id
               WHERE s.status = 'pending' AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= ?)
               ORDER BY s.created_at LIMIT 20""",
            (now,),
        ).fetchall()
    finally:
        db.close()
    delivered = 0
    for row in rows:
        try:
            res = cli.submit_decision(
                claim_id=row["claim_id"],
                policy_number=row["policy_number"],
                decision_version=int(row["decision_version"]),
                decision=row["decision"],
                payable_amount=row["payable_amount"],
                idempotency_key=row["idempotency_key"],
                correlation_id=row["correlation_id"],
            )
            code = "DUPLICATE_ACK" if res.get("duplicate") else "ACCEPTED"
            db = database.connect()
            try:
                db.execute(
                    """UPDATE soap_submissions SET status='accepted', core_reference=?,
                       core_status=?, response_code=?, attempts=attempts+1, last_error=NULL,
                       updated_at=? WHERE idempotency_key=?""",
                    (res.get("core_reference"), res.get("status"), code, database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            delivered += 1
        except SoapFaultError as exc:
            attempts = int(row["attempts"] or 0) + 1
            terminal = exc.code in _NON_RETRYABLE_FAULTS or attempts >= 8
            db = database.connect()
            try:
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** attempts))).isoformat()
                db.execute(
                    """UPDATE soap_submissions SET status=?, attempts=?, next_attempt_at=?,
                       last_error=?, updated_at=? WHERE idempotency_key=?""",
                    ("failed" if terminal else "pending", attempts, None if terminal else next_at, str(exc), database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            if terminal:
                database.append_audit(row["claim_id"], "system", "core_submission_failed", {"error": str(exc)})
        except Exception as exc:
            attempts = int(row["attempts"] or 0) + 1
            terminal = attempts >= 8
            db = database.connect()
            try:
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** attempts))).isoformat()
                db.execute(
                    """UPDATE soap_submissions SET status=?, attempts=?, next_attempt_at=?,
                       last_error=?, updated_at=? WHERE idempotency_key=?""",
                    ("failed" if terminal else "pending", attempts, None if terminal else next_at, str(exc), database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            if terminal:
                database.append_audit(row["claim_id"], "system", "core_submission_failed", {"error": str(exc)})
    return delivered


def refresh_core_status(client: CoreClient | None = None) -> int:
    cli = client or CoreClient()
    db = database.connect()
    try:
        rows = db.execute(
            """SELECT * FROM soap_submissions
               WHERE status = 'accepted' AND (core_status IS NULL OR core_status NOT IN ('APPROVED','REJECTED','HELD','PAID'))
               LIMIT 20"""
        ).fetchall()
    finally:
        db.close()
    updated = 0
    for row in rows:
        try:
            st = cli.claim_status(row["claim_id"], correlation_id=row["correlation_id"])
            c_status = (st.get("core_status") or "").upper()
            c_pay = st.get("core_payable")
            expected = {"approve": "APPROVED", "reject": "REJECTED"}.get(row["decision"].casefold(), c_status)
            discrepancy = None
            if c_status in _TERMINAL_CORE_STATUSES:
                diffs = []
                if c_status != expected:
                    diffs.append(f"status:{row['decision']}!={c_status}")
                if c_pay and row["payable_amount"] and Decimal(str(c_pay)) != Decimal(str(row["payable_amount"])):
                    diffs.append(f"payable:{row['payable_amount']}!={c_pay}")
                if diffs:
                    discrepancy = "; ".join(diffs)
            db = database.connect()
            try:
                db.execute(
                    """UPDATE soap_submissions SET core_status=?, core_payable=?,
                       reconciled_at=?, discrepancy=?, updated_at=? WHERE idempotency_key=?""",
                    (c_status, c_pay, database.utcnow() if c_status in _TERMINAL_CORE_STATUSES else None, discrepancy, database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            if discrepancy and not row["discrepancy"]:
                database.append_audit(row["claim_id"], "system", "core_mismatch", {"discrepancy": discrepancy})
            updated += 1
        except Exception:
            continue
    return updated


def sync_policies(client: CoreClient | None = None) -> int:
    cli = client or CoreClient()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    db = database.connect()
    try:
        rows = db.execute(
            """SELECT DISTINCT c.policy_number FROM claims c
               LEFT JOIN core_policies cp ON cp.policy_number = c.policy_number
               WHERE cp.policy_number IS NULL OR cp.fetched_at < ?
               LIMIT 20""",
            (cutoff,),
        ).fetchall()
    finally:
        db.close()
    synced = 0
    sim = 1 if os.getenv("SOAP_SIMULATED_CORE", "false").casefold() in {"1", "true", "yes"} else 0
    for r in rows:
        pol = r["policy_number"]
        corr = str(uuid.uuid4())
        try:
            data = cli.get_policy(pol, correlation_id=corr)
            db = database.connect()
            try:
                db.execute(
                    """INSERT OR REPLACE INTO core_policies(
                        policy_number, lookup_status, plan_name, member_name, member_dob,
                        sum_insured, start_date, end_date, policy_status, simulated,
                        correlation_id, fetched_at
                    ) VALUES (?, 'found', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        pol, data.get("plan_name"), data.get("member_name"), data.get("member_dob"),
                        data.get("sum_insured"), data.get("start_date"), data.get("end_date"),
                        data.get("policy_status"), sim, corr, database.utcnow(),
                    ),
                )
                db.commit()
            finally:
                db.close()
            synced += 1
        except SoapFaultError as exc:
            if exc.code == "POLICY_NOT_FOUND":
                db = database.connect()
                try:
                    db.execute(
                        """INSERT OR REPLACE INTO core_policies(
                            policy_number, lookup_status, simulated, correlation_id, fetched_at
                        ) VALUES (?, 'not_found', ?, ?, ?)""",
                        (pol, sim, corr, database.utcnow()),
                    )
                    db.commit()
                finally:
                    db.close()
                synced += 1
        except Exception:
            continue
    return synced


def reconcile(claim_id: str) -> dict[str, Any] | None:
    db = database.connect()
    try:
        row = db.execute(
            """SELECT * FROM soap_submissions WHERE claim_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (claim_id,),
        ).fetchone()
        if not row:
            return None
        mode = _soap_mode()
        if mode == "mock":
            matches: bool | None = row["status"] == "accepted"
            c_status = row["decision"]
        else:
            c_status = row["core_status"]
            if c_status and c_status.upper() in _TERMINAL_CORE_STATUSES:
                matches = not bool(row["discrepancy"])
            else:
                matches = None
        result = {
            "claim_id": claim_id,
            "submission_status": row["status"],
            "core_status": c_status,
            "core_reference": row["core_reference"],
            "core_payable": row["core_payable"],
            "discrepancy": row["discrepancy"],
            "matches": matches,
            "simulated": bool(row["simulated"]),
            "correlation_id": row["correlation_id"],
        }
        if matches is False and mode == "mock":
            database.append_audit(claim_id, "system", "core_mismatch", {"simulated": True})
        return result
    finally:
        db.close()


def core_status_summary() -> dict[str, Any]:
    db = database.connect()
    try:
        counts = {
            "pending": db.execute("SELECT COUNT(*) FROM soap_submissions WHERE status='pending'").fetchone()[0],
            "accepted": db.execute("SELECT COUNT(*) FROM soap_submissions WHERE status='accepted'").fetchone()[0],
            "failed": db.execute("SELECT COUNT(*) FROM soap_submissions WHERE status='failed'").fetchone()[0],
            "discrepancies": db.execute("SELECT COUNT(*) FROM soap_submissions WHERE discrepancy IS NOT NULL").fetchone()[0],
            "policies_found": db.execute("SELECT COUNT(*) FROM core_policies WHERE lookup_status='found'").fetchone()[0],
            "policies_not_found": db.execute("SELECT COUNT(*) FROM core_policies WHERE lookup_status='not_found'").fetchone()[0],
        }
    finally:
        db.close()
    return {
        "mode": os.getenv("SOAP_MODE", "mock"),
        "integration_thread_alive": bool(_integration_thread and _integration_thread.is_alive()),
        **counts,
    }


def _integration_loop() -> None:
    poll = float(os.getenv("SOAP_POLL_SECONDS", "10"))
    while not _integration_stop.is_set():
        try:
            deliver_pending()
            refresh_core_status()
            sync_policies()
        except Exception:
            pass
        _integration_stop.wait(poll)


def start_integration() -> None:
    global _integration_thread
    if os.getenv("SOAP_MODE", "mock").strip().casefold() != "http":
        return
    if _integration_thread and _integration_thread.is_alive():
        return
    _integration_stop.clear()
    _integration_thread = threading.Thread(target=_integration_loop, name="soap-integration", daemon=True)
    _integration_thread.start()


def stop_integration() -> None:
    _integration_stop.set()
    if _integration_thread and _integration_thread.is_alive():
        _integration_thread.join(timeout=3)
