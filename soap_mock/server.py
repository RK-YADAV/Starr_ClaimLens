from __future__ import annotations

import json
import os
import random
import sqlite3
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from fastapi import FastAPI, Request, Response

try:
    from defusedxml import ElementTree as SafeET  # type: ignore[import-not-found]
except ImportError:
    from xml.etree import ElementTree as SafeET

_NS = "urn:starr:core:v1"
_SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"

app = FastAPI(title="Starr Core SOAP Mock")


def _db_path() -> Path:
    p = Path(os.getenv("MOCK_SOAP_DB", "data/soap_mock.sqlite3"))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(_db_path(), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute(
        """CREATE TABLE IF NOT EXISTS submissions (
            idempotency_key TEXT PRIMARY KEY,
            claim_id TEXT NOT NULL,
            policy_number TEXT NOT NULL,
            decision_version INTEGER NOT NULL,
            decision TEXT NOT NULL,
            payable_amount TEXT,
            core_reference TEXT NOT NULL,
            created_at REAL NOT NULL
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            expires_at REAL NOT NULL
        )"""
    )
    return c


def _policies() -> dict[str, dict]:
    p = Path(os.getenv("MOCK_SOAP_POLICIES", "data/soap_mock_policies.json"))
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {str(d.get("PolicyNumber")): d for d in data}
    return {str(k): v for k, v in data.items()}


def _find(root: any, suffix: str) -> str | None:
    for node in root.iter():
        if node.tag == suffix or node.tag.endswith("}" + suffix):
            return (node.text or "").strip()
    return None


def _soap_ok(body_xml: str) -> Response:
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{_SOAP_ENV}" xmlns:core="{_NS}">'
        f"<soapenv:Body>{body_xml}</soapenv:Body>"
        f"</soapenv:Envelope>"
    )
    return Response(content=xml, media_type="text/xml; charset=utf-8")


def _soap_fault(code: str, msg: str, status: int = 500) -> Response:
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{_SOAP_ENV}" xmlns:core="{_NS}">'
        f"<soapenv:Body><soapenv:Fault>"
        f"<faultcode>soapenv:Server</faultcode>"
        f"<faultstring>{xml_escape(msg)}</faultstring>"
        f"<detail><core:ErrorCode>{xml_escape(code)}</core:ErrorCode></detail>"
        f"</soapenv:Fault></soapenv:Body>"
        f"</soapenv:Envelope>"
    )
    return Response(content=xml, media_type="text/xml; charset=utf-8", status_code=status)


def _wsdl(url: str) -> Response:
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
             xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
             xmlns:tns="{_NS}"
             targetNamespace="{_NS}">
  <service name="StarrCoreService">
    <port name="StarrCorePort" binding="tns:StarrCoreBinding">
      <soap:address location="{xml_escape(url)}"/>
    </port>
  </service>
</definitions>"""
    return Response(content=xml, media_type="text/xml; charset=utf-8")


@app.get("/")
@app.get("/soap")
def get_wsdl(request: Request, wsdl: str | None = None) -> Response:
    base = str(request.url).split("?", 1)[0]
    return _wsdl(base)


@app.post("/")
@app.post("/soap")
async def soap_endpoint(request: Request) -> Response:
    min_lat = float(os.getenv("MOCK_SOAP_MIN_LATENCY", "0"))
    max_lat = float(os.getenv("MOCK_SOAP_MAX_LATENCY", "0"))
    if max_lat > 0:
        time.sleep(random.uniform(min_lat, max_lat))
    fault_rate = float(os.getenv("MOCK_SOAP_FAULT_RATE", "0"))
    if fault_rate > 0 and random.random() < fault_rate:
        return _soap_fault("TRANSIENT_FAILURE", "Simulated 503", status=503)

    body_bytes = await request.body()
    root = SafeET.fromstring(body_bytes)
    ttl = float(os.getenv("MOCK_SOAP_SESSION_TTL", "120"))
    settle = float(os.getenv("MOCK_SOAP_SETTLE_SECONDS", "20"))
    lost_rate = float(os.getenv("MOCK_SOAP_LOST_RESPONSE_RATE", "0"))

    if any(n.tag.endswith("Login") for n in root.iter()):
        user = _find(root, "Username") or ""
        pw = _find(root, "Password") or ""
        exp_user = os.getenv("MOCK_SOAP_USERNAME", "starr_user")
        exp_pw = os.getenv("MOCK_SOAP_PASSWORD", "starr_pass")
        if user != exp_user or pw != exp_pw:
            return _soap_fault("AUTH_FAILED", "Invalid credentials")
        tok = uuid.uuid4().hex
        db = _conn()
        try:
            db.execute("INSERT INTO sessions(token, expires_at) VALUES (?, ?)", (tok, time.time() + ttl))
            db.commit()
        finally:
            db.close()
        return _soap_ok(
            f"<core:LoginResponse><core:SessionToken>{tok}</core:SessionToken>"
            f"<core:ExpiresInSeconds>{int(ttl)}</core:ExpiresInSeconds></core:LoginResponse>"
        )

    # Validate session for all other ops
    tok = _find(root, "SessionToken")
    if not tok:
        return _soap_fault("INVALID_SESSION", "Missing session token")
    db = _conn()
    try:
        srow = db.execute("SELECT expires_at FROM sessions WHERE token = ?", (tok,)).fetchone()
    finally:
        db.close()
    if not srow:
        return _soap_fault("INVALID_SESSION", "Unknown session token")
    if time.time() > float(srow["expires_at"]):
        return _soap_fault("SESSION_EXPIRED", "Session expired")

    if any(n.tag.endswith("SubmitClaimDecision") for n in root.iter()):
        cid = _find(root, "ClaimId") or ""
        pol = _find(root, "PolicyNumber") or ""
        ver = int(_find(root, "DecisionVersion") or "0")
        dec = _find(root, "Decision") or ""
        pay = _find(root, "PayableAmount") or "0.00"
        idem = _find(root, "IdempotencyKey") or ""
        if not cid or not pol or not dec or not idem or ver < 1:
            return _soap_fault("VALIDATION_FAILED", "Missing required fields")
        db = _conn()
        try:
            existing = db.execute("SELECT * FROM submissions WHERE idempotency_key = ?", (idem,)).fetchone()
            if existing:
                if existing["claim_id"] != cid or existing["decision"] != dec or (existing["payable_amount"] or "") != pay:
                    return _soap_fault("IDEMPOTENCY_CONFLICT", "Idempotency key reused with different payload")
                return _soap_ok(
                    f"<core:SubmitClaimDecisionResponse>"
                    f"<core:CoreReference>{xml_escape(existing['core_reference'])}</core:CoreReference>"
                    f"<core:Duplicate>true</core:Duplicate>"
                    f"<core:Status>RECEIVED</core:Status>"
                    f"</core:SubmitClaimDecisionResponse>"
                )
            ref = f"CORE-{uuid.uuid4().hex[:10].upper()}"
            db.execute(
                """INSERT INTO submissions(idempotency_key, claim_id, policy_number, decision_version, decision, payable_amount, core_reference, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (idem, cid, pol, ver, dec, pay, ref, time.time()),
            )
            db.commit()
        finally:
            db.close()
        if lost_rate > 0 and random.random() < lost_rate:
            return _soap_fault("LOST_RESPONSE", "Simulated 504 after commit", status=504)
        return _soap_ok(
            f"<core:SubmitClaimDecisionResponse>"
            f"<core:CoreReference>{ref}</core:CoreReference>"
            f"<core:Duplicate>false</core:Duplicate>"
            f"<core:Status>RECEIVED</core:Status>"
            f"</core:SubmitClaimDecisionResponse>"
        )

    if any(n.tag.endswith("GetClaimStatus") for n in root.iter()):
        cid = _find(root, "ClaimId") or ""
        db = _conn()
        try:
            row = db.execute("SELECT * FROM submissions WHERE claim_id = ? ORDER BY created_at DESC LIMIT 1", (cid,)).fetchone()
        finally:
            db.close()
        if not row:
            return _soap_fault("CLAIM_NOT_FOUND", "Unknown claim")
        elapsed = time.time() - float(row["created_at"])
        if elapsed < settle:
            st = "RECEIVED"
            reason = ""
        elif row["decision"].casefold() == "reject":
            st = "REJECTED"
            reason = ""
        else:
            pol_info = _policies().get(row["policy_number"]) or {}
            si = pol_info.get("SumInsured")
            if si is not None and float(row["payable_amount"] or 0) > float(si):
                st = "HELD"
                reason = "SUM_INSURED_EXCEEDED"
            else:
                st = "APPROVED"
                reason = ""
        return _soap_ok(
            f"<core:GetClaimStatusResponse>"
            f"<core:ClaimId>{xml_escape(cid)}</core:ClaimId>"
            f"<core:Status>{st}</core:Status>"
            f"<core:PayableAmount>{xml_escape(row['payable_amount'] or '0.00')}</core:PayableAmount>"
            f"<core:Reason>{xml_escape(reason)}</core:Reason>"
            f"</core:GetClaimStatusResponse>"
        )

    if any(n.tag.endswith("GetPolicy") for n in root.iter()):
        pol = _find(root, "PolicyNumber") or ""
        info = _policies().get(pol)
        if not info:
            return _soap_fault("POLICY_NOT_FOUND", "Unknown policy")
        return _soap_ok(
            f"<core:GetPolicyResponse>"
            f"<core:PolicyNumber>{xml_escape(str(info.get('PolicyNumber', pol)))}</core:PolicyNumber>"
            f"<core:PlanName>{xml_escape(str(info.get('PlanName') or ''))}</core:PlanName>"
            f"<core:MemberName>{xml_escape(str(info.get('MemberName') or ''))}</core:MemberName>"
            f"<core:MemberDob>{xml_escape(str(info.get('MemberDob') or ''))}</core:MemberDob>"
            f"<core:SumInsured>{xml_escape(str(info.get('SumInsured') or ''))}</core:SumInsured>"
            f"<core:StartDate>{xml_escape(str(info.get('StartDate') or ''))}</core:StartDate>"
            f"<core:Status>{xml_escape(str(info.get('Status') or 'ACTIVE'))}</core:Status>"
            f"</core:GetPolicyResponse>"
        )

    return _soap_fault("VALIDATION_FAILED", "Unknown SOAP operation")
