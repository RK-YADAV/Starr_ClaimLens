from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

import httpx
from dotenv import load_dotenv

from copilot import database
from copilot.tracing import claim_span, set_span_error


def _load_soap_settings() -> None:
    disabled = os.getenv("PYTHON_DOTENV_DISABLED", "").strip().casefold()
    if disabled in {"1", "true", "yes"}:
        return
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env", override=False)
    load_dotenv(project_root / "secrets.env", override=False)

try:
    from defusedxml import ElementTree as SafeET  # type: ignore[import-not-found]
except ImportError:
    from xml.etree import ElementTree as SafeET

logger = logging.getLogger(__name__)

_NS = "http://starrhealth.example/core/v1"
_SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
_integration_stop = threading.Event()
_integration_thread: threading.Thread | None = None

_TERMINAL_CORE_STATUSES = {"APPROVED", "REJECTED", "HELD", "PAID"}
_NON_RETRYABLE_FAULTS = {"AUTH_FAILED", "VALIDATION_FAILED", "INVALID_REQUEST", "IDEMPOTENCY_CONFLICT", "POLICY_NOT_FOUND", "CLAIM_NOT_FOUND"}


def _service_date(raw: str | None) -> str | None:
    value = str(raw or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return None


class PolicyNotFound(RuntimeError):
    pass


class LocalPolicySource:
    def __init__(self, path: Path | None = None):
        self.path = path or Path(os.getenv("MOCK_SOAP_POLICIES", "data/soap_mock_policies.json"))

    def get_policy(self, policy_number: str, correlation_id: str | None = None) -> dict[str, Any]:
        policies = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        if isinstance(policies, list):
            policies = {str(item.get("PolicyNumber", "")).strip().upper(): item for item in policies}
        normalized = str(policy_number).strip().upper()
        record = next((value for key, value in policies.items() if str(key).strip().upper() == normalized or str(value.get("PolicyNumber", "")).strip().upper() == normalized), None)
        if not record:
            raise PolicyNotFound("POLICY_NOT_FOUND")
        return {"policy_number": normalized, "plan_name": record.get("PlanName") or None,
                "member_name": record.get("MemberName") or None, "member_dob": record.get("MemberDob") or None,
                "member_age": record.get("Age") or None, "member_gender": record.get("Gender") or None,
                "sum_insured": record.get("SumInsured") or None, "start_date": record.get("StartDate") or None,
                "end_date": record.get("EndDate") or None, "policy_status": record.get("Status") or None}

    def fingerprint(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.is_file() else "missing"


class HttpCorePolicySource:
    def __init__(self, client: "CoreClient | None" = None): self.client = client or CoreClient(timeout_seconds=7, max_attempts=2)
    def get_policy(self, policy_number: str, correlation_id: str | None = None) -> dict[str, Any]:
        return self.client.get_policy(str(policy_number).strip().upper(), correlation_id)


def policy_source() -> Any:
    return LocalPolicySource() if _soap_mode() == "mock" else HttpCorePolicySource()


def lookup_policy_cached(policy_number: str, max_age_hours: int = 24, claim_id: str | None = None) -> dict[str, Any] | None:
    normalized = str(policy_number).strip().upper()
    db = database.connect()
    try:
        row = db.execute("SELECT * FROM core_policies WHERE upper(trim(policy_number))=?", (normalized,)).fetchone()
    finally:
        db.close()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
    source = policy_source()
    source_fp = source.fingerprint() if hasattr(source, "fingerprint") else "http"
    if row and row["fetched_at"] >= cutoff and row["lookup_status"] != "error" and row["source_fingerprint"] == source_fp:
        return dict(row)
    if row and row["lookup_status"] == "error" and row["next_attempt_at"] and row["next_attempt_at"] > database.utcnow() and row["source_fingerprint"] == source_fp:
        return dict(row)
    try:
        corr = str(uuid.uuid4())
        context = claim_span("claim.soap.get_policy", claim_id, attributes={
            "soap.operation": "GetPolicy", "soap.correlation_id": corr,
            "soap.mode": _soap_mode(), "policy.lookup_source": "live_fetch",
        }) if claim_id else nullcontext(None)
        with context as span:
            data = source.get_policy(normalized, corr)
            if span is not None:
                span.set_attribute("policy.lookup_status", "found")
        record = {"policy_number": normalized, "lookup_status": "found", "plan_name": data.get("plan_name"),
                  "member_name": data.get("member_name"), "member_dob": data.get("member_dob"), "sum_insured": data.get("sum_insured"),
                  "member_age": data.get("member_age"), "member_gender": data.get("member_gender"),
                  "start_date": data.get("start_date"), "end_date": data.get("end_date"), "policy_status": data.get("policy_status"),
                  "simulated": int(_soap_mode() == "mock"), "correlation_id": corr, "fetched_at": database.utcnow(),
                  "error_code": None, "attempts": 0, "next_attempt_at": None, "source_fingerprint": source_fp}
    except PolicyNotFound:
        record = {"policy_number": normalized, "lookup_status": "not_found", "plan_name": None, "member_name": None, "member_dob": None,
                  "member_age": None, "member_gender": None, "sum_insured": None, "start_date": None, "end_date": None, "policy_status": None, "simulated": int(_soap_mode() == "mock"),
                  "correlation_id": str(uuid.uuid4()), "fetched_at": database.utcnow(), "error_code": "POLICY_NOT_FOUND", "attempts": 1, "next_attempt_at": None, "source_fingerprint": source_fp}
    except Exception as exc:
        attempt = (int(row["attempts"] or 0) if row else 0) + 1
        record = {"policy_number": normalized, "lookup_status": "error", "plan_name": None, "member_name": None, "member_dob": None,
                  "member_age": None, "member_gender": None, "sum_insured": None, "start_date": None, "end_date": None, "policy_status": None, "simulated": int(_soap_mode() == "mock"),
                  "correlation_id": str(uuid.uuid4()), "fetched_at": database.utcnow(), "error_code": type(exc).__name__, "attempts": attempt,
                  "next_attempt_at": (datetime.now(timezone.utc) + timedelta(seconds=min(3600, 2 ** min(attempt, 12)))).isoformat(), "source_fingerprint": source_fp}
    db = database.connect()
    try:
        db.execute("""INSERT OR REPLACE INTO core_policies(policy_number,lookup_status,plan_name,member_name,member_dob,member_age,member_gender,sum_insured,start_date,end_date,policy_status,simulated,correlation_id,fetched_at,error_code,attempts,next_attempt_at,source_fingerprint)
                      VALUES (:policy_number,:lookup_status,:plan_name,:member_name,:member_dob,:member_age,:member_gender,:sum_insured,:start_date,:end_date,:policy_status,:simulated,:correlation_id,:fetched_at,:error_code,:attempts,:next_attempt_at,:source_fingerprint)""", record)
        db.commit()
    finally:
        db.close()
    return record


class SoapFaultError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


def _envelope(body_xml: str, correlation_id: str, session_token: str | None = None) -> str:
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{_SOAP_ENV}" xmlns:core="{_NS}">'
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
        _load_soap_settings()
        self.endpoint = endpoint or os.getenv("SOAP_ENDPOINT", "https://d1zpa9eaxy19y4.cloudfront.net/core")
        self.username = username if username is not None else os.getenv("SOAP_USERNAME", "")
        self.password = password if password is not None else os.getenv("SOAP_PASSWORD", "")
        self.timeout_seconds = timeout_seconds if timeout_seconds is not None else float(os.getenv("SOAP_TIMEOUT_SECONDS", "15"))
        self.max_attempts = max_attempts if max_attempts is not None else int(os.getenv("SOAP_MAX_ATTEMPTS", "3"))
        self.backoff_seconds = backoff_seconds if backoff_seconds is not None else float(os.getenv("SOAP_BACKOFF_SECONDS", "0.5"))
        self._client = http_client
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._session_calls = 0
        self._lock = threading.Lock()

    def _post(self, operation: str, xml_body: str, correlation_id: str, session_token: str | None = None) -> Any:
        payload = _envelope(xml_body, correlation_id, session_token)
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{_NS}/{operation}"'}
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
                    logger.info("soap op=%s corr=%s attempt=%d/%d endpoint_host=%s status=%s ms=%d",
                                operation, correlation_id, attempt, self.max_attempts,
                                urlsplit(self.endpoint).hostname or "unknown", status_code, elapsed_ms)
                    if status_code in (502, 503, 504):
                        last_exc = SoapFaultError(f"HTTP_{status_code}", "Transient HTTP error")
                    else:
                        root = SafeET.fromstring(resp.text)
                        fault_code = _find_text(root, "ErrorCode")
                        if status_code >= 500 or fault_code:
                            code = fault_code or "SOAP_FAULT"
                            logger.warning("soap op=%s corr=%s attempt=%d fault_code=%s status=%s",
                                           operation, correlation_id, attempt, code, status_code)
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
                    logger.info("soap op=%s corr=%s attempt=%d/%d endpoint_host=%s status=ERR error=%s ms=%d",
                                operation, correlation_id, attempt, self.max_attempts,
                                urlsplit(self.endpoint).hostname or "unknown", type(exc).__name__, elapsed_ms)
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
            if not force and self._token and now < self._token_expires_at - 10 and self._session_calls < 24:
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
            ttl = float(_find_text(root, "ExpiresInSeconds") or "300")
            if not tok:
                raise SoapFaultError("AUTH_FAILED", "No session token returned")
            self._token = tok
            self._token_expires_at = time.monotonic() + ttl
            self._session_calls = 0
            return tok

    def _call_authed(self, operation: str, body_xml: str, correlation_id: str | None = None) -> Any:
        corr = correlation_id or str(uuid.uuid4())
        tok = self._ensure_session(force=False)
        body = self._with_session_token(body_xml, tok)
        try:
            root = self._post(operation, body, corr)
            self._session_calls += 1
            return root
        except SoapFaultError as exc:
            if exc.code in ("SESSION_EXPIRED", "INVALID_SESSION"):
                tok = self._ensure_session(force=True)
                root = self._post(operation, self._with_session_token(body_xml, tok), corr)
                self._session_calls += 1
                return root
            raise

    @staticmethod
    def _with_session_token(body_xml: str, token: str) -> str:
        end = body_xml.find(">")
        if end < 0:
            raise ValueError("invalid SOAP operation body")
        value = f"<core:SessionToken>{xml_escape(token)}</core:SessionToken>"
        return body_xml[:end + 1] + value + body_xml[end + 1:]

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
            f"<core:Decision>{xml_escape(decision.upper())}</core:Decision>"
            f"<core:PayableAmount>{xml_escape(payable_amount or '0.00')}</core:PayableAmount>"
            f"<core:Remarks></core:Remarks>"
            f"<core:RequestId>{xml_escape(idempotency_key)}</core:RequestId>"
            f"</core:SubmitClaimDecision>"
        )
        root = self._call_authed("SubmitClaimDecision", body, correlation_id=correlation_id)
        return {
            "core_reference": _find_text(root, "ReferenceNumber"),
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
            "core_reference": _find_text(root, "ReferenceNumber"),
            "reason": _find_text(root, "Reason"),
        }

    def get_policy(self, policy_number: str, correlation_id: str | None = None) -> dict[str, Any]:
        body = f"<core:GetPolicy><core:PolicyNumber>{xml_escape(policy_number)}</core:PolicyNumber></core:GetPolicy>"
        root = self._call_authed("GetPolicy", body, correlation_id=correlation_id)
        return {
            "policy_number": _find_text(root, "PolicyNumber") or policy_number,
            "plan_name": _find_text(root, "Plan") or _find_text(root, "PlanName"),
            "member_name": _find_text(root, "MemberName"),
            "member_dob": _service_date(_find_text(root, "DateOfBirth") or _find_text(root, "MemberDob")),
            "member_age": _find_text(root, "Age"),
            "member_gender": _find_text(root, "Gender"),
            "sum_insured": _find_text(root, "SumInsured"),
            "start_date": _service_date(_find_text(root, "FirstPolicyStartDate") or _find_text(root, "StartDate")),
            "end_date": _service_date(_find_text(root, "EndDate")),
            "policy_status": _find_text(root, "Status") or None,
        }


def _soap_mode() -> str:
    _load_soap_settings()
    mode = os.getenv("SOAP_MODE", "mock").strip().casefold()
    if mode not in {"mock", "http"}:
        raise RuntimeError("SOAP_MODE_UNSUPPORTED")
    return mode


def claim_payment_state(claim_id: str, db: Any | None = None) -> dict[str, Any]:
    owns_db = db is None
    db = db or database.connect()
    try:
        rows = [dict(row) for row in db.execute(
            "SELECT * FROM soap_submissions WHERE claim_id=? ORDER BY decision_version DESC, created_at DESC",
            (claim_id,),
        ).fetchall()]
    finally:
        if owns_db:
            db.close()
    possible = any(
        row.get("status") in {"pending", "failed"}
        or (row.get("status") == "accepted" and str(row.get("core_status") or "").upper() != "REJECTED")
        for row in rows
    )
    return {"may_have_been_sent": possible, "latest": rows[0] if rows else None, "submissions": rows}


def submit(claim_id: str, decision: str, payable_amount: str | None, *, db: Any | None = None) -> dict[str, Any]:
    """Submit a claim decision either to the local mock or the HTTP outbox."""
    mode = _soap_mode()
    owns_db = db is None
    db = db or database.connect()
    try:
        latest = db.execute(
            "SELECT * FROM soap_submissions WHERE claim_id = ? ORDER BY decision_version DESC, created_at DESC LIMIT 1",
            (claim_id,),
        ).fetchone()
        def money_key(value: Any) -> Decimal | None:
            if value in (None, ""):
                return None
            try:
                return Decimal(str(value)).quantize(Decimal("0.01"))
            except Exception:
                return None
        if latest and str(latest["decision"]).casefold() == str(decision).casefold() and money_key(latest["payable_amount"]) == money_key(payable_amount):
            if latest["status"] == "failed" and mode == "http":
                db.execute(
                    "UPDATE soap_submissions SET status='pending', next_attempt_at=?, last_error=NULL, updated_at=? WHERE idempotency_key=?",
                    (database.utcnow(), database.utcnow(), latest["idempotency_key"]),
                )
                if owns_db:
                    db.commit()
                return {**dict(latest), "status": "pending", "reused": True, "requeued": True}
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
            if owns_db:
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
        if owns_db:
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
        if owns_db:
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
        with claim_span(
            "claim.soap.submit_decision",
            row["claim_id"],
            attributes={
                "soap.operation": "SubmitClaimDecision",
                "soap.correlation_id": row["correlation_id"],
                "soap.mode": _soap_mode(),
                "soap.attempt": int(row["attempts"] or 0) + 1,
                "claim.decision": row["decision"],
            },
        ) as span:
          try:
            res = cli.submit_decision(claim_id=row["claim_id"], policy_number=row["policy_number"],
                decision_version=int(row["decision_version"]), decision=row["decision"],
                payable_amount=row["payable_amount"], idempotency_key=row["idempotency_key"],
                correlation_id=row["correlation_id"])
            span.set_attribute("soap.response.status", str(res.get("status") or "unknown"))
            span.set_attribute("soap.response.duplicate", bool(res.get("duplicate")))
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
            set_span_error(span, exc.code)
            attempts = int(row["attempts"] or 0) + 1
            refused = exc.code in _NON_RETRYABLE_FAULTS
            terminal = refused or attempts >= 8
            db = database.connect()
            try:
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** attempts))).isoformat()
                db.execute(
                    """UPDATE soap_submissions SET status=?, attempts=?, next_attempt_at=?,
                       last_error=?, updated_at=? WHERE idempotency_key=?""",
                    ("rejected" if refused else "failed" if terminal else "pending", attempts, None if terminal else next_at, exc.code, database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            if terminal:
                database.append_audit(row["claim_id"], "system", "core_submission_failed", {"error_code": exc.code, "definitive_refusal": refused})
          except Exception as exc:
            set_span_error(span, type(exc).__name__)
            attempts = int(row["attempts"] or 0) + 1
            terminal = attempts >= 8
            db = database.connect()
            try:
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=min(300, 2 ** attempts))).isoformat()
                db.execute(
                    """UPDATE soap_submissions SET status=?, attempts=?, next_attempt_at=?,
                       last_error=?, updated_at=? WHERE idempotency_key=?""",
                    ("failed" if terminal else "pending", attempts, None if terminal else next_at, type(exc).__name__, database.utcnow(), row["idempotency_key"]),
                )
                db.commit()
            finally:
                db.close()
            if terminal:
                database.append_audit(row["claim_id"], "system", "core_submission_failed", {"error_type": type(exc).__name__, "may_have_been_sent": True})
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
            with claim_span(
                "claim.soap.get_claim_status",
                row["claim_id"],
                attributes={
                    "soap.operation": "GetClaimStatus",
                    "soap.correlation_id": row["correlation_id"],
                    "soap.mode": _soap_mode(),
                },
            ) as span:
                st = cli.claim_status(row["claim_id"], correlation_id=row["correlation_id"])
                span.set_attribute("soap.response.status", str(st.get("core_status") or "unknown"))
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
        except Exception as exc:
            continue
    return updated


def sync_policies(client: CoreClient | None = None) -> int:
    cli = client or policy_source()
    source_fp = cli.fingerprint() if hasattr(cli, "fingerprint") else "http"
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    db = database.connect()
    try:
        rows = db.execute(
            """SELECT upper(trim(c.policy_number)) AS policy_number, cp.next_attempt_at
               FROM claims c LEFT JOIN core_policies cp ON upper(trim(cp.policy_number)) = upper(trim(c.policy_number))
               WHERE cp.policy_number IS NULL OR cp.source_fingerprint IS NULL OR cp.source_fingerprint != ? OR ((cp.lookup_status='error' AND (cp.next_attempt_at IS NULL OR cp.next_attempt_at <= ?)) OR cp.fetched_at < ?)
               GROUP BY upper(trim(c.policy_number)) ORDER BY cp.next_attempt_at IS NOT NULL, cp.next_attempt_at""",
            (source_fp, database.utcnow(), cutoff),
        ).fetchall()
    finally:
        db.close()
    synced = 0
    sim = 1 if os.getenv("SOAP_MODE", "mock").casefold() == "mock" or os.getenv("SOAP_SIMULATED_CORE", "false").casefold() in {"1", "true", "yes"} else 0
    for r in rows:
        pol = str(r["policy_number"]).strip().upper()
        corr = str(uuid.uuid4())
        db = database.connect()
        try:
            previous_row = db.execute("SELECT * FROM core_policies WHERE upper(trim(policy_number))=?", (pol,)).fetchone()
            previous = dict(previous_row) if previous_row else {}
        finally: db.close()
        try:
            data = cli.get_policy(pol, correlation_id=corr)
            db = database.connect()
            try:
                db.execute(
                    """INSERT OR REPLACE INTO core_policies(
                        policy_number, lookup_status, plan_name, member_name, member_dob,
                        member_age, member_gender, sum_insured, start_date, end_date, policy_status, simulated,
                        correlation_id, fetched_at, error_code, attempts, next_attempt_at, source_fingerprint
                    ) VALUES (?, 'found', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, NULL, ?)""",
                    (
                        pol, data.get("plan_name"), data.get("member_name"), data.get("member_dob"),
                        data.get("member_age"), data.get("member_gender"), data.get("sum_insured"), data.get("start_date"), data.get("end_date"),
                        data.get("policy_status"), sim, corr, database.utcnow(), source_fp,
                    ),
                )
                db.commit()
            finally:
                db.close()
            synced += 1
            changed = {k: {"before": previous.get(k), "after": data.get(k)} for k in ("plan_name","member_name","member_dob","member_age","member_gender","sum_insured","start_date","end_date","policy_status") if previous.get(k) != data.get(k)}
            if changed: _reevaluate_ready_claims(pol, changed)
        except (SoapFaultError, PolicyNotFound) as exc:
            code = getattr(exc, "code", "POLICY_NOT_FOUND")
            if code == "POLICY_NOT_FOUND":
                db = database.connect()
                try:
                    db.execute(
                        """INSERT OR REPLACE INTO core_policies(
                            policy_number, lookup_status, simulated, correlation_id, fetched_at, error_code, attempts, next_attempt_at, source_fingerprint
                        ) VALUES (?, 'not_found', ?, ?, ?, 'POLICY_NOT_FOUND', 1, NULL, ?)""",
                        (pol, sim, corr, database.utcnow(), source_fp),
                    )
                    db.commit()
                finally:
                    db.close()
                synced += 1
            else:
                db = database.connect()
                try:
                    attempts = 1
                    next_at = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
                    db.execute("""INSERT OR REPLACE INTO core_policies(policy_number,lookup_status,simulated,correlation_id,fetched_at,error_code,attempts,next_attempt_at,source_fingerprint)
                                  VALUES (?, 'error', ?, ?, ?, ?, ?, ?, ?)""", (pol, sim, corr, database.utcnow(), code, attempts, next_at, source_fp))
                    db.commit()
                finally:
                    db.close()
        except Exception as exc:
            db = database.connect()
            try:
                old = db.execute("SELECT attempts FROM core_policies WHERE upper(trim(policy_number))=?", (pol,)).fetchone()
                attempts = (int(old["attempts"] or 0) if old else 0) + 1
                wait = min(3600, 2 ** min(attempts, 12))
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat()
                db.execute("""INSERT OR REPLACE INTO core_policies(policy_number,lookup_status,simulated,correlation_id,fetched_at,error_code,attempts,next_attempt_at,source_fingerprint)
                              VALUES (?, 'error', ?, ?, ?, ?, ?, ?, ?)""", (pol, sim, corr, database.utcnow(), type(exc).__name__, attempts, next_at, source_fp))
                db.commit()
            finally:
                db.close()
    return synced


def _reevaluate_ready_claims(policy_number: str, changed: dict[str, Any]) -> None:
    from copilot.evaluate import evaluate_claim
    from copilot.worker import _read_stored_file
    db = database.connect()
    audits: list[tuple[str, dict[str, Any]]] = []
    try:
        claims = db.execute("SELECT claim_id, policy_number, result_json, details_json, network_status, network_status_source FROM claims WHERE upper(trim(policy_number))=? AND status='ready'", (policy_number,)).fetchall()
        for claim in claims:
            old_details = json.loads(claim["details_json"] or "{}")
            fields = old_details.get("fields") or {}
            if any(isinstance(value, dict) and value.get("provenance") == "human" for value in fields.values()):
                continue
            rows = [dict(row) for row in db.execute("SELECT * FROM stored_files WHERE claim_id=?", (claim["claim_id"],)).fetchall()]
            docs = [_read_stored_file(row) for row in rows]
            hashes = [row["sha256"] for row in rows]
            before = json.loads(claim["result_json"] or "{}")
            network_status = bool(claim["network_status"]) if claim["network_status"] is not None else None
            result, details, decision = evaluate_claim(
                claim["claim_id"], policy_number, docs, hashes, files=rows,
                record_fingerprints=False, network_status=network_status,
                network_status_source=claim["network_status_source"],
            )
            db.execute("BEGIN IMMEDIATE")
            if claim_payment_state(claim["claim_id"], db=db)["may_have_been_sent"]:
                db.rollback()
                continue
            changed_row = db.execute("UPDATE claims SET result_json=?, details_json=?, updated_at=?, recommendation_at=? WHERE claim_id=? AND status='ready'",
                       (json.dumps(result, default=str), json.dumps(details, default=str), database.utcnow(), database.utcnow(), claim["claim_id"]))
            if changed_row.rowcount:
                audits.append((claim["claim_id"], {"changed_fields": changed,
                    "decision_before": before.get("decision"), "decision_after": decision.decision}))
            db.commit()
    finally: db.close()
    for claim_id, payload in audits:
        database.append_audit(claim_id, "system", "core-policy-sync", payload)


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
    _load_soap_settings()
    if _integration_thread and _integration_thread.is_alive():
        return
    _integration_stop.clear()
    _integration_thread = threading.Thread(target=_integration_loop, name="soap-integration", daemon=True)
    _integration_thread.start()


def stop_integration() -> None:
    _integration_stop.set()
    if _integration_thread and _integration_thread.is_alive():
        _integration_thread.join(timeout=3)
