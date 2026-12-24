from __future__ import annotations

import html
import json
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from copilot import database, soap
from copilot import auth
from copilot.ingestion import IntakeError, validate_file_url
from copilot.models import FIELD_NAMES
from copilot.worker import start_worker, stop_worker


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    auth.ensure_bootstrap_admin()
    start_worker()
    yield
    stop_worker()


app = FastAPI(
    title="Starr Health Claims Copilot",
    version="0.1.0",
    description="Local-first, officer-reviewed claims recommendation MVP.",
    lifespan=lifespan,
)


class EvalClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    policy_number: str = Field(min_length=1, max_length=80)
    files: list[str] = Field(min_length=1)
    network: Literal[True]

    @field_validator("files")
    @classmethod
    def check_file_urls(cls, urls: list[str]) -> list[str]:
        if len(urls) > int(os.getenv("MAX_FILES_PER_CLAIM", "20")):
            raise ValueError("file_count_limit_exceeded")
        for url in urls:
            try:
                validate_file_url(url)
            except IntakeError as exc:
                raise ValueError(str(exc)) from exc
        return urls


class OfficerAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "approve",
        "reject",
        "query",
        "override",
        "request_resubmission",
        "accept_field",
        "correct_field",
    ]
    reason: str | None = Field(default=None, max_length=1000)
    decision: Literal["approve", "partial", "reject", "query"] | None = None
    payable_amount: str | None = None
    field: str | None = None
    value: str | None = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=12, max_length=1024)
    role: Literal["officer", "senior_officer", "operations", "admin"]


def _eval_enabled() -> bool:
    return os.getenv("EVAL_HOOK_ENABLED", "false").strip().casefold() == "true"


def _public_base_url() -> str:
    base = os.getenv("PUBLIC_API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(500, "PUBLIC_API_BASE_URL is invalid")
    return base


def _result_from_row(row: dict[str, Any]) -> dict[str, Any] | None:
    if not row["result_json"]:
        return None
    result = json.loads(row["result_json"])
    if result.get("payable_amount") is not None:
        result["payable_amount"] = Decimal(str(result["payable_amount"]))
    fields = result.get("fields", {})
    if fields.get("total_billed") is not None:
        fields["total_billed"] = Decimal(str(fields["total_billed"]))
    return result


def _decimal_json_response(payload: Any, status_code: int = 200) -> Response:
    markers: dict[str, str] = {}
    marker_prefix = f"__starr_decimal_{uuid4().hex}_"

    def replace_decimals(value: Any) -> Any:
        if isinstance(value, Decimal):
            marker = f"{marker_prefix}{len(markers)}__"
            markers[marker] = format(value.quantize(Decimal("0.01")), "f")
            return marker
        if isinstance(value, dict):
            return {key: replace_decimals(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace_decimals(item) for item in value]
        return value

    encoded = json.dumps(replace_decimals(payload), ensure_ascii=False)
    for marker, number in markers.items():
        encoded = encoded.replace(json.dumps(marker), number)
    return Response(
        content=encoded,
        status_code=status_code,
        media_type="application/json",
    )


@app.post("/auth/login")
def login(request: Request, credentials: LoginRequest, response: Response) -> dict[str, Any]:
    origin = request.headers.get("origin")
    if origin:
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if origin.rstrip("/") != expected.rstrip("/"):
            raise HTTPException(403, "login_origin_invalid")
    user = auth.authenticate(credentials.username, credentials.password, request)
    csrf_token = auth.set_session(response, user["username"])
    return {"username": user["username"], "role": user["role"], "csrf_token": csrf_token}


@app.post("/auth/logout")
def logout(
    request: Request,
    response: Response,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.current_user),
    starr_session: str | None = Cookie(default=None, alias=auth.SESSION_COOKIE),
) -> dict[str, str]:
    auth.require_csrf(request, user, x_csrf_token)
    auth.destroy_session(response, starr_session)
    return {"status": "logged_out"}


@app.get("/auth/session")
def session_info(user: dict[str, str] = Depends(auth.current_user)) -> dict[str, str]:
    return {
        "username": user["username"],
        "role": user["role"],
        "expires_at": user["expires_at"],
    }


@app.post("/auth/users", status_code=201)
def create_user(
    request: Request,
    user_request: UserCreateRequest,
    x_csrf_token: str | None = Header(default=None),
    administrator: dict[str, str] = Depends(auth.require_roles("admin")),
) -> dict[str, str]:
    auth.require_csrf(request, administrator, x_csrf_token)
    auth.create_user(
        user_request.username, user_request.password, user_request.role
    )
    database.append_audit(
        "SYSTEM",
        administrator["username"],
        "user_created",
        {"username": user_request.username, "role": user_request.role},
    )
    return {"username": user_request.username, "role": user_request.role}


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    try:
        db = database.connect()
        db.execute("SELECT 1").fetchone()
        db.close()
        storage_path = Path(os.getenv("DATA_DIR", "data")).resolve()
        storage_path.mkdir(parents=True, exist_ok=True)
        storage_ready = os.access(storage_path, os.W_OK)
        return {
            "status": "ok" if storage_ready else "degraded",
            "database": "ready",
            "object_store": "local_filesystem",
            "object_store_ready": storage_ready,
            "soap_mode": os.getenv("SOAP_MODE", "mock"),
            "llm_mode": os.getenv("LLM_MODE", "disabled"),
        }
    except Exception:
        raise HTTPException(503, "local dependencies are not ready")


@app.get("/ops/readiness")
def readiness() -> dict[str, Any]:
    return {
        "worker": "in_process_single_worker",
        "soap": os.getenv("SOAP_MODE", "mock"),
        "soap_simulated": os.getenv("SOAP_MODE", "mock") == "mock",
        "eval_hook_enabled": _eval_enabled(),
        "llm": os.getenv("LLM_MODE", "disabled"),
    }


@app.post("/api/eval/claims", status_code=202)
def submit_eval_claim(request: EvalClaimRequest) -> JSONResponse:
    if not _eval_enabled():
        raise HTTPException(404, "not found")
    database.init_db()
    now = database.utcnow()
    db = database.connect()
    try:
        db.execute(
            """INSERT INTO claims(
                claim_id, policy_number, file_urls, status, created_at, updated_at
            ) VALUES (?, ?, ?, 'queued', ?, ?)""",
            (
                request.claim_id,
                request.policy_number,
                json.dumps(request.files),
                now,
                now,
            ),
        )
        db.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "claim_id_already_exists") from exc
    finally:
        db.close()
    database.append_audit(
        request.claim_id,
        "evaluation_intake",
        "claim_queued",
        {"file_count": len(request.files), "policy_number": request.policy_number},
    )
    return JSONResponse(
        status_code=202,
        content={
            "status_url": (
                f"{_public_base_url()}/api/eval/claims/{request.claim_id}/status"
            )
        },
    )


@app.get("/api/eval/claims/{claim_id}/status")
def eval_claim_status(claim_id: str) -> JSONResponse:
    if not _eval_enabled():
        raise HTTPException(404, "not found")
    row = database.claim_record(claim_id)
    if not row:
        raise HTTPException(404, "claim_not_found")
    if row["status"] == "failed":
        return JSONResponse(
            {"status": "failed", "reason_code": row["error_code"] or "PIPELINE_FAILED"}
        )
    if row["status"] not in {"ready", "decided"}:
        status = "queued" if row["status"] in {"queued", "awaiting_resubmission"} else "processing"
        return JSONResponse({"status": status})
    result = _result_from_row(row)
    if not result or set(result) != {"decision", "payable_amount", "fields", "fraud_flags"}:
        raise HTTPException(500, "incomplete_recommendation")
    if set(result["fields"]) != set(FIELD_NAMES):
        raise HTTPException(500, "incomplete_field_set")
    if result["decision"] not in {"approve", "partial", "reject", "query"}:
        raise HTTPException(500, "invalid_decision_value")
    if not set(result["fraud_flags"]).issubset(
        {"duplicate_bill", "impossible_dates", "total_mismatch", "name_age_mismatch"}
    ):
        raise HTTPException(500, "invalid_fraud_flag")
    return _decimal_json_response({"status": "ready", "result": result})


@app.get("/api/claims")
def list_claims(
    status: str | None = None,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> list[dict[str, Any]]:
    db = database.connect()
    try:
        query = "SELECT claim_id, policy_number, status, created_at, updated_at, error_code FROM claims"
        args: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            args = (status,)
        query += " ORDER BY created_at"
        return [dict(row) for row in db.execute(query, args)]
    finally:
        db.close()


@app.get("/workbench/queue")
def workbench_queue(
    status: str | None = None,
    policy: str | None = None,
    age_minutes: int | None = Query(default=None, ge=0),
    sort: Literal["oldest", "newest"] = "oldest",
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> list[dict[str, Any]]:
    db = database.connect()
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if policy:
            clauses.append("policy_number = ?")
            params.append(policy)
        if age_minutes is not None:
            clauses.append("created_at <= ?")
            deadline = datetime.now(timezone.utc).timestamp() - age_minutes * 60
            clauses.append("julianday(created_at) <= julianday(?)")
            params = [*params, datetime.fromtimestamp(deadline, timezone.utc).isoformat()]
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        direction = "DESC" if sort == "newest" else "ASC"
        rows = db.execute(
            f"""SELECT claim_id, policy_number, status, created_at, updated_at,
                       recommendation_at, error_code
                FROM claims{where} ORDER BY created_at {direction}""",
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


@app.get("/workbench/claims/{claim_id}")
def workbench_claim(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    row = database.claim_record(claim_id)
    if not row:
        raise HTTPException(404, "claim_not_found")
    details = json.loads(row["details_json"]) if row.get("details_json") else None
    if details:
        for item in details.get("files", []):
            item["source_url"] = (
                f"/workbench/claims/{claim_id}/files/{item['file_id']}"
            )
            item.pop("object_path", None)
    return _decimal_json_response({
        "claim_id": claim_id,
        "policy_number": row["policy_number"],
        "status": row["status"],
        "result": _result_from_row(row),
        "details": details,
        "audit": database.audit_for(claim_id),
        "soap_simulated": os.getenv("SOAP_MODE", "mock") == "mock",
    })


@app.post("/workbench/claims/{claim_id}/actions")
def workbench_action(
    request: Request,
    claim_id: str,
    action: OfficerAction,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(
        auth.require_roles("officer", "senior_officer", "admin")
    ),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    reason_required = {"override", "reject", "correct_field", "request_resubmission"}
    if action.action in reason_required and not (action.reason or "").strip():
        raise HTTPException(422, "reason_required")
    if action.action == "override" and user["role"] not in {"senior_officer", "admin"}:
        raise HTTPException(403, "senior_officer_required")
    if action.action in {"accept_field", "correct_field"}:
        if action.field not in FIELD_NAMES:
            raise HTTPException(422, "valid_field_required")
        if action.action == "correct_field" and action.value is None:
            raise HTTPException(422, "value_required")
    decision = action.decision or action.action
    if action.action == "override" and not action.decision:
        raise HTTPException(422, "decision_required_for_override")
    prior = _result_from_row(claim)
    if action.action == "approve" and (
        not prior or prior.get("payable_amount") is None
    ):
        raise HTTPException(422, "defensible_payable_amount_required")
    if (
        action.action == "override"
        and action.decision == "approve"
        and action.payable_amount is None
        and (not prior or prior.get("payable_amount") is None)
    ):
        raise HTTPException(422, "payable_amount_required_for_approval")
    if action.action == "approve" and os.getenv("SOAP_MODE", "mock").casefold() != "mock":
        raise HTTPException(503, "external_soap_adapter_not_configured")
    payload: dict[str, Any] = {
        "reason": action.reason,
        "prior_recommendation": prior,
        "action": action.action,
    }
    if action.action == "correct_field":
        payload.update({"field": action.field, "value": action.value, "provenance": "human"})
    if action.action == "accept_field":
        payload.update({"field": action.field, "provenance": "human"})
    if action.action in {"approve", "reject", "query", "override"}:
        payload["new_decision"] = decision
        if action.payable_amount is not None:
            try:
                amount = Decimal(action.payable_amount)
            except InvalidOperation as exc:
                raise HTTPException(422, "invalid_payable_amount") from exc
            if not amount.is_finite() or amount < 0:
                raise HTTPException(422, "invalid_payable_amount")
            payload["new_payable_amount"] = format(amount.quantize(Decimal("0.01")), "f")
    updated_result = dict(prior) if prior else None
    updated_details = (
        json.loads(claim["details_json"]) if claim.get("details_json") else {}
    )
    if action.action in {"accept_field", "correct_field"}:
        updated_details.setdefault("fields", {}).setdefault(action.field, {})
        field_record = updated_details["fields"][action.field]
        if action.action == "correct_field":
            value: Any = action.value
            if action.field == "total_billed":
                try:
                    amount_value = Decimal(action.value or "")
                except InvalidOperation as exc:
                    raise HTTPException(422, "invalid_field_value") from exc
                if not amount_value.is_finite() or amount_value < 0:
                    raise HTTPException(422, "invalid_field_value")
                value = format(amount_value.quantize(Decimal("0.01")), "f")
            field_record["value"] = value
            payload["value"] = value
        field_record["provenance"] = "human"
        field_record["confidence"] = 1.0
        field_record["review_required"] = False
        field_record["source"] = None
        if updated_result:
            result_value = value if action.action == "correct_field" else field_record.get("value")
            if action.field == "total_billed" and result_value is not None:
                result_value = Decimal(str(result_value))
            updated_result["fields"][action.field] = result_value
    elif action.action in {"approve", "reject", "query", "override"} and updated_result:
        updated_result["decision"] = decision
        if action.action == "reject" or (action.action == "override" and decision == "reject"):
            updated_result["payable_amount"] = Decimal("0.00")
        elif action.payable_amount is not None:
            updated_result["payable_amount"] = Decimal(payload["new_payable_amount"])
    database.append_audit(claim_id, user["username"], action.action, payload)

    submission = None
    if action.action == "approve":
        assert updated_result is not None
        payable = updated_result["payable_amount"]
        submission = soap.submit(claim_id, "approve", str(payable))
        database.append_audit(
            claim_id,
            user["username"],
            "core_submission",
            {
                "simulated": submission["simulated"],
                "status": submission["status"],
                "correlation_id": submission["correlation_id"],
            },
        )
    db = database.connect()
    try:
        if updated_result is not None:
            db.execute(
                "UPDATE claims SET result_json = ? WHERE claim_id = ?",
                (json.dumps(updated_result, ensure_ascii=False, default=str), claim_id),
            )
        if action.action in {"accept_field", "correct_field"}:
            db.execute(
                "UPDATE claims SET details_json = ? WHERE claim_id = ?",
                (json.dumps(updated_details, ensure_ascii=False), claim_id),
            )
        target_status = {
            "request_resubmission": "awaiting_resubmission",
            "accept_field": "ready",
            "correct_field": "ready",
        }.get(action.action, "decided")
        db.execute(
            "UPDATE claims SET status = ?, updated_at = ? WHERE claim_id = ?",
            (target_status, database.utcnow(), claim_id),
        )
        db.commit()
    finally:
        db.close()
    return {"claim_id": claim_id, "action": action.action, "submission": submission}


@app.get("/workbench/claims/{claim_id}/files/{file_id}")
def workbench_file(
    claim_id: str,
    file_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> FileResponse:
    db = database.connect()
    try:
        row = db.execute(
            """SELECT object_path, filename, media_type FROM stored_files
               WHERE claim_id = ? AND file_id = ?""",
            (claim_id, file_id),
        ).fetchone()
    finally:
        db.close()
    if not row:
        raise HTTPException(404, "file_not_found")
    path = Path(row["object_path"]).resolve()
    root = (Path(os.getenv("DATA_DIR", "data")).resolve() / "objects" / claim_id).resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(404, "file_not_found")
    return FileResponse(
        path,
        media_type=row["media_type"],
        filename=Path(row["filename"]).name,
        content_disposition_type="inline",
    )


@app.get("/workbench/claims/{claim_id}/reconciliation")
def workbench_reconciliation(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    if not database.claim_record(claim_id):
        raise HTTPException(404, "claim_not_found")
    result = soap.reconcile(claim_id)
    return result or {"claim_id": claim_id, "status": "not_submitted"}


@app.get("/workbench/metrics")
def workbench_metrics(
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    db = database.connect()
    try:
        rows = db.execute(
            """SELECT claim_id, created_at, recommendation_at, status, result_json, details_json
               FROM claims WHERE recommendation_at IS NOT NULL"""
        ).fetchall()
        durations = []
        officer_waits = []
        decisions: dict[str, int] = {}
        reason_counts: dict[str, int] = {}
        for row in rows:
            start = datetime.fromisoformat(row["created_at"])
            end = datetime.fromisoformat(row["recommendation_at"])
            durations.append(max(0.0, (end - start).total_seconds()))
            result = json.loads(row["result_json"] or "{}")
            name = result.get("decision", "unknown")
            decisions[name] = decisions.get(name, 0) + 1
            details = json.loads(row["details_json"] or "{}")
            for reason_code in details.get("reason_codes", []):
                reason_counts[reason_code] = reason_counts.get(reason_code, 0) + 1
            for event in database.audit_for(row["claim_id"]):
                if event["actor"] not in {"system", "evaluation_intake"}:
                    action_time = datetime.fromisoformat(event["created_at"])
                    officer_waits.append(
                        max(0.0, (action_time - end).total_seconds())
                    )
                    break
        durations.sort()
        officer_waits.sort()
        def percentile(fraction: float) -> float | None:
            if not durations:
                return None
            index = round(fraction * (len(durations) - 1))
            return round(durations[index], 3)
        def wait_percentile(fraction: float) -> float | None:
            if not officer_waits:
                return None
            index = round(fraction * (len(officer_waits) - 1))
            return round(officer_waits[index], 3)
        return {
            "sample_count": len(durations),
            "intake_to_recommendation_seconds": {
                "median": percentile(0.5),
                "p90": percentile(0.9),
            },
            "recommendation_to_first_officer_action_seconds": {
                "sample_count": len(officer_waits),
                "median": wait_percentile(0.5),
                "p90": wait_percentile(0.9),
            },
            "decisions": decisions,
            "reason_codes": reason_counts,
        }
    finally:
        db.close()


def _workbench_css() -> str:
    return """
:root{
  --ink:#15202b;
  --muted:#5b6b7c;
  --line:#d5dde6;
  --panel:rgba(255,252,248,.88);
  --teal:#0f5c61;
  --teal-deep:#0a3f43;
  --teal-soft:#e4f1f2;
  --sand:#f3ebe0;
  --warn:#8a5a12;
  --warn-soft:#f7ecda;
  --ok:#1f6b4a;
  --ok-soft:#e5f3ec;
  --danger:#8b2e2e;
  --danger-soft:#f6e6e6;
  --shadow:0 18px 50px rgba(21,32,43,.08);
  --radius:14px;
  --font-display:"Fraunces",Georgia,serif;
  --font-body:"Figtree",ui-sans-serif,sans-serif;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0;min-height:100vh;color:var(--ink);
  font:16px/1.55 var(--font-body);
  background:
    radial-gradient(1200px 600px at 8% -10%, #d7ecee 0%, transparent 55%),
    radial-gradient(900px 500px at 100% 0%, #efe4d4 0%, transparent 45%),
    linear-gradient(180deg, #f7f4ef 0%, #eef3f5 48%, #e8eef1 100%);
}
body::before{
  content:"";position:fixed;inset:0;pointer-events:none;opacity:.35;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.8' numOctaves='4' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='120' height='120' filter='url(%23n)' opacity='.35'/%3E%3C/svg%3E");
  mix-blend-mode:soft-light;
}
a{color:var(--teal);text-decoration-thickness:1px;text-underline-offset:3px}
a:hover{color:var(--teal-deep)}
.shell{position:relative;z-index:1;width:min(1120px,calc(100% - 2rem));margin:0 auto;padding:2.25rem 0 3.5rem}
.brand-mark{
  font-family:var(--font-display);font-weight:600;font-size:clamp(2.4rem,5vw,3.6rem);
  letter-spacing:-.03em;line-height:1;color:var(--teal-deep);margin:0;
  animation:rise .7s ease both;
}
.brand-mark span{display:block;font-size:.38em;font-weight:500;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);margin-top:.55rem;font-family:var(--font-body)}
.lede{max-width:38rem;color:var(--muted);margin:1rem 0 0;animation:rise .7s .08s ease both}
.topbar{display:flex;flex-wrap:wrap;gap:1rem 1.5rem;align-items:end;justify-content:space-between;margin-bottom:2rem}
.nav-links{display:flex;gap:1rem;flex-wrap:wrap;font-size:.92rem;animation:rise .7s .12s ease both}
.banner{
  display:flex;gap:.85rem;align-items:flex-start;margin:1.5rem 0 1.75rem;padding:1rem 1.1rem;
  border-left:3px solid #c8943a;background:var(--warn-soft);color:var(--warn);
  animation:rise .7s .16s ease both;
}
.banner strong{display:block;color:var(--ink);font-weight:650;margin-bottom:.15rem}
.panel{
  background:var(--panel);backdrop-filter:blur(10px);border:1px solid rgba(213,221,230,.9);
  border-radius:var(--radius);box-shadow:var(--shadow);padding:1.25rem 1.35rem;
  animation:rise .75s .2s ease both;
}
.panel h2,.section h2{
  font-family:var(--font-display);font-size:1.35rem;font-weight:600;margin:0 0 .85rem;letter-spacing:-.02em
}
.queue-meta{display:flex;justify-content:space-between;gap:1rem;align-items:baseline;margin-bottom:1rem}
.queue-meta p{margin:0;color:var(--muted);font-size:.92rem}
table{width:100%;border-collapse:collapse}
th{
  text-align:left;font-size:.72rem;letter-spacing:.08em;text-transform:uppercase;
  color:var(--muted);font-weight:650;padding:.55rem .4rem;border-bottom:1px solid var(--line)
}
td{padding:.95rem .4rem;border-bottom:1px solid var(--line);vertical-align:middle}
tbody tr{transition:background .2s ease, transform .2s ease}
tbody tr:hover{background:rgba(15,92,97,.04)}
.claim-id{font-weight:650;letter-spacing:-.01em}
.status{
  display:inline-block;font-size:.78rem;font-weight:650;letter-spacing:.02em;
  padding:.28rem .55rem;border-radius:999px;background:var(--teal-soft);color:var(--teal-deep);
  text-transform:capitalize;
}
.status.ready,.status.decided{background:var(--ok-soft);color:var(--ok)}
.status.failed{background:var(--danger-soft);color:var(--danger)}
.status.queued,.status.processing,.status.awaiting_resubmission{background:var(--warn-soft);color:var(--warn)}
.btn,.link-btn{
  appearance:none;border:0;cursor:pointer;font:inherit;font-weight:650;
  border-radius:10px;padding:.65rem 1rem;transition:transform .15s ease, background .2s ease, opacity .2s ease;
}
.btn{background:var(--teal);color:#fff}
.btn:hover{background:var(--teal-deep);transform:translateY(-1px)}
.btn.secondary{background:transparent;color:var(--teal-deep);border:1px solid rgba(15,92,97,.28)}
.btn.secondary:hover{background:var(--teal-soft)}
.btn.danger{background:var(--danger)}
.btn.danger:hover{background:#6f2323}
.btn:disabled{opacity:.55;cursor:not-allowed;transform:none}
.link-btn{background:transparent;color:var(--teal);padding:.35rem .2rem}
.auth-grid{display:grid;gap:.85rem;max-width:22rem}
label{display:grid;gap:.35rem;font-size:.86rem;font-weight:650;color:var(--muted)}
input,select,textarea{
  width:100%;font:inherit;color:var(--ink);border:1px solid var(--line);border-radius:10px;
  padding:.7rem .8rem;background:#fff;outline:none;transition:border-color .15s ease, box-shadow .15s ease;
}
input:focus,select:focus,textarea:focus{border-color:rgba(15,92,97,.55);box-shadow:0 0 0 3px rgba(15,92,97,.12)}
.muted{color:var(--muted)}
.error{color:var(--danger);font-size:.9rem;min-height:1.2em}
.hidden{display:none !important}
.back{display:inline-flex;align-items:center;gap:.35rem;margin-bottom:1.25rem;font-weight:650}
.hero-claim{animation:rise .7s ease both}
.hero-claim h1{
  font-family:var(--font-display);font-size:clamp(1.9rem,4vw,2.7rem);margin:.2rem 0 .35rem;
  letter-spacing:-.03em;line-height:1.05
}
.meta-row{display:flex;flex-wrap:wrap;gap:.55rem .9rem;color:var(--muted);font-size:.92rem;margin-bottom:1.4rem}
.rec-strip{
  display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1rem;margin:0 0 1.5rem;
  animation:rise .7s .1s ease both;
}
.rec-item{
  padding:1rem 1.05rem;border-radius:var(--radius);background:rgba(255,252,248,.75);
  border:1px solid rgba(213,221,230,.85);
}
.rec-item .label{font-size:.72rem;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-weight:650}
.rec-item .value{font-family:var(--font-display);font-size:1.55rem;margin-top:.35rem;letter-spacing:-.02em}
.section{margin:0 0 1.35rem;animation:rise .7s .16s ease both}
.fields{display:grid;gap:0}
.field-row{
  display:grid;grid-template-columns:11rem 1fr auto;gap:1rem;align-items:start;
  padding:.85rem 0;border-bottom:1px solid var(--line);
}
.field-row .key{color:var(--muted);font-size:.86rem;font-weight:650;text-transform:capitalize}
.field-row .val{font-weight:600;word-break:break-word}
.chip{
  font-size:.75rem;font-weight:650;color:var(--muted);background:rgba(21,32,43,.05);
  border-radius:999px;padding:.2rem .55rem;white-space:nowrap;
}
.flag-list,.calc-list{margin:0;padding:0;list-style:none;display:grid;gap:.65rem}
.flag-list li,.calc-list li{
  padding:.8rem .95rem;border-radius:12px;background:var(--warn-soft);border:1px solid rgba(200,148,58,.2)
}
.actions{
  display:grid;gap:1rem;margin-top:.5rem;
}
.action-row{display:flex;flex-wrap:wrap;gap:.65rem;align-items:end}
.action-row .grow{flex:1 1 12rem}
.empty{
  padding:2.2rem 1rem;text-align:center;color:var(--muted);
}
@keyframes rise{
  from{opacity:0;transform:translateY(12px)}
  to{opacity:1;transform:translateY(0)}
}
@media (max-width:800px){
  .rec-strip{grid-template-columns:1fr}
  .field-row{grid-template-columns:1fr;gap:.25rem}
  .field-row .chip{justify-self:start}
}
:root{
  --ink:#172b3a;
  --muted:#667987;
  --line:#e2e9eb;
  --panel:#fff;
  --teal:#087f78;
  --teal-deep:#075c58;
  --teal-soft:#e7f5f2;
  --warn:#8b5d17;
  --warn-soft:#fff5df;
  --ok:#19704e;
  --ok-soft:#e8f6ee;
  --danger:#a33e42;
  --danger-soft:#fff0ef;
  --shadow:0 10px 32px rgba(24,49,61,.055);
  --radius:16px;
  --font-display:ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
  --font-body:ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
}
body{
  background:
    radial-gradient(800px 360px at 90% -12%,rgba(8,127,120,.09),transparent 65%),
    #f5f8f8;
}
body::before{display:none}
.shell{width:min(1180px,calc(100% - 2.5rem));padding:1.55rem 0 3rem}
.topbar{align-items:center;margin-bottom:1.35rem}
.brand-mark{
  display:flex;align-items:center;gap:.75rem;font-size:1.5rem;
  letter-spacing:-.04em;color:var(--ink);animation:none
}
.brand-mark::before{
  content:"✦";display:grid;place-items:center;width:2.55rem;height:2.55rem;
  border-radius:12px;background:var(--teal);color:white;font-size:1.05rem;
  letter-spacing:0;font-weight:750
}
.brand-mark span{
  display:inline;margin:0;color:var(--muted);font-size:.77rem;
  letter-spacing:.04em;font-weight:650;font-family:var(--font-body)
}
.lede{margin:.45rem 0 0 3.3rem;max-width:unset;font-size:.88rem;animation:none}
.nav-links{align-items:center;animation:none}
.nav-links a{font-weight:600;text-decoration:none}
.banner{
  margin:0 0 1rem;padding:.8rem 1rem;border:1px solid #f0dfb8;border-left:3px solid #d5a545;
  border-radius:12px;animation:none
}
.panel{
  padding:1.2rem 1.3rem;border-color:var(--line);border-radius:var(--radius);
  box-shadow:var(--shadow);animation:none
}
.panel h2,.section h2{font-family:var(--font-body);font-size:1.08rem;font-weight:700;letter-spacing:-.015em}
.queue-meta{align-items:center;margin-bottom:1.1rem}
.queue-meta h2{margin-bottom:.2rem}
.queue-meta p{font-size:.84rem}
.btn,.link-btn{border-radius:10px;font-size:.9rem}
.btn{background:var(--teal)}
.btn:hover{background:var(--teal-deep)}
.btn.secondary{background:#fff;border-color:var(--line);color:var(--ink)}
.btn.secondary:hover{background:#f4f8f8}
.link-btn{font-size:.86rem}
.auth-grid{max-width:30rem;grid-template-columns:1fr 1fr;align-items:end}
.auth-grid .btn,.auth-grid .error{grid-column:1/-1}
label{color:#516572}
input,select,textarea{border-color:#dbe4e6;border-radius:10px}
input:focus,select:focus,textarea:focus{border-color:var(--teal);box-shadow:0 0 0 3px rgba(8,127,120,.12)}
.status{font-size:.74rem;letter-spacing:0;padding:.3rem .6rem}
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px}
table{min-width:620px}
th{padding:.75rem .9rem;background:#f8fafa;border-bottom-color:var(--line);font-size:.68rem}
td{padding:.82rem .9rem;border-bottom-color:#edf1f2;font-size:.9rem}
tbody tr:last-child td{border-bottom:0}
.claim-id{font-variant-numeric:tabular-nums}
.queue-tools{
  display:flex;flex-wrap:wrap;gap:.65rem;align-items:center;justify-content:space-between;
  margin:0 0 .85rem
}
.queue-tools .search{max-width:22rem;flex:1 1 14rem}
.queue-tools .filter{width:auto;min-width:10rem}
.queue-count{font-size:.82rem;color:var(--muted);white-space:nowrap}
.overview{
  display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.8rem;margin:0 0 1rem
}
.metric-card{
  display:flex;justify-content:space-between;align-items:center;gap:.75rem;
  padding:.85rem 1rem;background:#fff;border:1px solid var(--line);border-radius:13px;
  box-shadow:0 4px 14px rgba(24,49,61,.025)
}
.metric-card .metric-label{color:var(--muted);font-size:.78rem;font-weight:600}
.metric-card .metric-value{font-size:1.4rem;line-height:1;font-weight:750;letter-spacing:-.04em}
.metric-dot{width:.55rem;height:.55rem;border-radius:50%;background:#afc0c5}
.metric-dot.waiting{background:#d7a23c}
.metric-dot.ready{background:#35a475}
.empty{
  margin:.6rem 0 0;padding:2.6rem 1rem;border:1px dashed #cbd9dc;
  border-radius:12px;background:#fbfdfd
}
.back{color:var(--muted);font-size:.9rem;text-decoration:none}
.hero-claim h1{font-family:var(--font-body);font-weight:750}
.rec-item{background:#fff}
.rec-item .value{font-family:var(--font-body);font-size:1.35rem;font-weight:700}
.field-row{grid-template-columns:12rem 1fr auto}
.flag-list li,.calc-list li{background:#fffaf0;border-color:#f1e4c7}
@media(max-width:700px){
  .shell{width:min(100% - 1.1rem,1180px);padding-top:1rem}
  .topbar{align-items:flex-start}
  .topbar .lede{max-width:32rem}
  .overview{grid-template-columns:1fr}
  .metric-card{padding:.75rem .9rem}
  .auth-grid{grid-template-columns:1fr}
  .auth-grid .btn,.auth-grid .error{grid-column:auto}
  .queue-meta{align-items:flex-start}
  .field-row{grid-template-columns:1fr auto;gap:.35rem .8rem}
  .field-row .key{grid-column:1/-1}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{scroll-behavior:auto!important;animation-duration:.01ms!important;transition-duration:.01ms!important}
}
"""


def _format_money(value: Any) -> str:
    if value is None or value == "":
        return "—"
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
        return f"₹{format(amount, 'f')}"
    except (InvalidOperation, ValueError):
        return html.escape(str(value))


def _humanize(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return html.escape(str(value).replace("_", " "))


@app.get("/", response_class=HTMLResponse)
def workbench_home() -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Starr Claims Copilot</title>
  <style>{_workbench_css()}</style>
</head>
<body>
  <main class="shell">
    <div class="topbar">
      <div>
        <p class="brand-mark">Starr<span>Health Claims Copilot</span></p>
        <p class="lede">Local officer workbench for recommendation review. Nothing here settles a claim or issues payment.</p>
      </div>
      <nav class="nav-links" aria-label="Workbench links">
        <a href="/docs">API docs</a>
        <a href="/healthz">Health</a>
        <button type="button" class="link-btn hidden" id="logout-btn">Sign out</button>
      </nav>
    </div>

    <aside class="banner" role="note">
      <div>
        <strong>Recommendation only</strong>
        Extracted fields are evidence leads. Mock core submissions stay simulated on this machine.
      </div>
    </aside>

    <section class="overview hidden" id="queue-overview" aria-label="Queue overview">
      <article class="metric-card"><span class="metric-label">Total claims</span><strong class="metric-value" id="metric-total">—</strong></article>
      <article class="metric-card"><span class="metric-label">Awaiting review</span><strong class="metric-value" id="metric-review">—</strong></article>
      <article class="metric-card"><span class="metric-label">Ready to review</span><strong class="metric-value" id="metric-ready">—</strong></article>
    </section>

    <section class="panel hidden" id="login-panel" aria-labelledby="login-title">
      <h2 id="login-title">Sign in to open the queue</h2>
      <p class="muted" style="margin-top:-.35rem;margin-bottom:1rem">Use the local bootstrap admin or an officer account created for this workstation.</p>
      <form class="auth-grid" id="login-form">
        <label>Username<input name="username" autocomplete="username" required></label>
        <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
        <button class="btn" type="submit">Continue</button>
        <p class="error" id="login-error" aria-live="polite"></p>
      </form>
    </section>

    <section class="panel hidden" id="queue-panel" aria-labelledby="queue-title">
      <div class="queue-meta">
        <div>
          <h2 id="queue-title">Claim queue</h2>
          <p id="session-line">Checking session…</p>
        </div>
        <button type="button" class="btn secondary" id="refresh-btn">Refresh</button>
      </div>
      <div id="queue-empty" class="empty hidden">No claims in the local queue yet.</div>
      <div class="queue-tools">
        <label class="search">Search claims
          <input id="queue-search" type="search" placeholder="Claim ID or policy number" autocomplete="off">
        </label>
        <label>Status
          <select class="filter" id="queue-status">
            <option value="">All statuses</option>
            <option value="queued">Queued</option>
            <option value="processing">Processing</option>
            <option value="ready">Ready</option>
            <option value="review">Review</option>
            <option value="awaiting_resubmission">Awaiting resubmission</option>
            <option value="decided">Decided</option>
            <option value="failed">Failed</option>
          </select>
        </label>
        <span class="queue-count" id="queue-count" aria-live="polite"></span>
      </div>
      <div class="table-wrap">
        <table id="queue-table" class="hidden">
          <thead>
            <tr><th>Claim</th><th>Policy</th><th>Status</th><th>Opened</th><th></th></tr>
          </thead>
          <tbody id="rows"></tbody>
        </table>
      </div>
    </section>
  </main>
  <script>
  const csrfKey = 'starr_csrf';
  const loginPanel = document.getElementById('login-panel');
  const queuePanel = document.getElementById('queue-panel');
  const queueOverview = document.getElementById('queue-overview');
  const rows = document.getElementById('rows');
  const queueTable = document.getElementById('queue-table');
  const queueEmpty = document.getElementById('queue-empty');
  const sessionLine = document.getElementById('session-line');
  const loginError = document.getElementById('login-error');
  const logoutBtn = document.getElementById('logout-btn');
  const searchInput = document.getElementById('queue-search');
  const statusFilter = document.getElementById('queue-status');
  const queueCount = document.getElementById('queue-count');
  const queueData = [];

  function statusClass(status) {{
    return 'status ' + String(status || '').replace(/\\s+/g, '_');
  }}

  function formatOpened(value) {{
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleString(undefined, {{ dateStyle: 'medium', timeStyle: 'short' }});
  }}

  function renderQueue() {{
    const search = searchInput.value.trim().toLocaleLowerCase();
    const selectedStatus = statusFilter.value;
    const filtered = queueData.filter((claim) => {{
      const matchesSearch = !search ||
        String(claim.claim_id || '').toLocaleLowerCase().includes(search) ||
        String(claim.policy_number || '').toLocaleLowerCase().includes(search);
      const matchesStatus = !selectedStatus || claim.status === selectedStatus;
      return matchesSearch && matchesStatus;
    }});
    queueCount.textContent = filtered.length + ' of ' + queueData.length + ' claims';
    queueTable.classList.toggle('hidden', filtered.length === 0);
    queueEmpty.classList.toggle('hidden', filtered.length !== 0 || queueData.length === 0);
    if (filtered.length === 0 && queueData.length > 0) {{
      queueEmpty.textContent = 'No claims match these filters. Try a different search.';
      queueEmpty.classList.remove('hidden');
    }} else {{
      queueEmpty.textContent = 'No claims in the local queue yet.';
    }}
    rows.replaceChildren(...filtered.map((claim) => {{
      const tr = document.createElement('tr');
      const cells = [
        Object.assign(document.createElement('td'), {{ className: 'claim-id', textContent: claim.claim_id }}),
        Object.assign(document.createElement('td'), {{ textContent: claim.policy_number }}),
        (() => {{
          const td = document.createElement('td');
          const badge = document.createElement('span');
          badge.className = statusClass(claim.status);
          badge.textContent = String(claim.status || '').replaceAll('_', ' ');
          td.appendChild(badge);
          return td;
        }})(),
        Object.assign(document.createElement('td'), {{ className: 'muted', textContent: formatOpened(claim.created_at) }}),
        (() => {{
          const td = document.createElement('td');
          const link = document.createElement('a');
          link.href = '/workbench/claims/' + encodeURIComponent(claim.claim_id) + '/view';
          link.textContent = 'Open claim →';
          link.setAttribute('aria-label', 'Open claim ' + claim.claim_id);
          td.appendChild(link);
          return td;
        }})(),
      ];
      cells.forEach((cell) => tr.appendChild(cell));
      return tr;
    }}));
  }}

  function showLogin(message) {{
    loginPanel.classList.remove('hidden');
    queuePanel.classList.add('hidden');
    queueOverview.classList.add('hidden');
    logoutBtn.classList.add('hidden');
    sessionLine.textContent = message || 'Sign in to load the local claim queue.';
    queueTable.classList.add('hidden');
    queueEmpty.classList.add('hidden');
  }}

  async function loadQueue() {{
    sessionLine.textContent = 'Loading queue…';
    const response = await fetch('/workbench/queue', {{ credentials: 'same-origin' }});
    if (response.status === 401) {{
      showLogin('Session required. Sign in below.');
      return;
    }}
    if (!response.ok) {{
      sessionLine.textContent = 'Queue unavailable (' + response.status + ').';
      return;
    }}
    const data = await response.json();
    loginPanel.classList.add('hidden');
    queuePanel.classList.remove('hidden');
    queueOverview.classList.remove('hidden');
    logoutBtn.classList.remove('hidden');
    queueData.splice(0, queueData.length, ...data);
    document.getElementById('metric-total').textContent = data.length;
    document.getElementById('metric-review').textContent =
      data.filter((claim) => ['review', 'awaiting_resubmission'].includes(claim.status)).length;
    document.getElementById('metric-ready').textContent =
      data.filter((claim) => ['ready', 'decided'].includes(claim.status)).length;
    const me = await fetch('/auth/session', {{ credentials: 'same-origin' }});
    if (me.ok) {{
      const user = await me.json();
      sessionLine.textContent = user.username + ' · ' + user.role.replaceAll('_', ' ');
    }} else {{
      sessionLine.textContent = data.length + ' claim' + (data.length === 1 ? '' : 's');
    }}
    if (!data.length) {{
      queueTable.classList.add('hidden');
      queueEmpty.classList.remove('hidden');
      queueCount.textContent = '0 claims';
      return;
    }}
    queueEmpty.classList.add('hidden');
    renderQueue();
  }}

  document.getElementById('login-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    loginError.textContent = '';
    const form = new FormData(event.currentTarget);
    const response = await fetch('/auth/login', {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        username: form.get('username'),
        password: form.get('password'),
      }}),
    }});
    if (!response.ok) {{
      const detail = await response.json().catch(() => ({{}}));
      loginError.textContent = detail.detail || ('Sign-in failed (' + response.status + ')');
      return;
    }}
    const payload = await response.json();
    sessionStorage.setItem(csrfKey, payload.csrf_token || '');
    await loadQueue();
  }});

  logoutBtn.addEventListener('click', async () => {{
    await fetch('/auth/logout', {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
    }});
    sessionStorage.removeItem(csrfKey);
    showLogin('Signed out.');
  }});

  document.getElementById('refresh-btn').addEventListener('click', () => loadQueue());
  searchInput.addEventListener('input', renderQueue);
  statusFilter.addEventListener('change', renderQueue);
  loadQueue().catch(() => showLogin('Unable to reach the local API.'));
  </script>
</body>
</html>"""


@app.get("/workbench/claims/{claim_id}/view", response_class=HTMLResponse)
def workbench_claim_page(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> str:
    row = database.claim_record(claim_id)
    if not row:
        raise HTTPException(404, "claim_not_found")
    result = _result_from_row(row) or {}
    details = json.loads(row["details_json"]) if row.get("details_json") else {}
    fields = details.get("fields") or {}
    lines = details.get("lines") or []
    flags = details.get("flags") or []
    steps = details.get("calculation_steps") or []
    safe_id = html.escape(claim_id)
    decision = _humanize(result.get("decision"))
    payable = _format_money(result.get("payable_amount"))
    status = _humanize(row.get("status"))
    policy = html.escape(str(row.get("policy_number") or "—"))

    field_rows = []
    for key in FIELD_NAMES:
        record = fields.get(key) or {}
        value = record.get("value", result.get("fields", {}).get(key))
        if key == "total_billed":
            display = _format_money(value)
        else:
            display = _humanize(value)
        provenance = html.escape(str(record.get("provenance") or "extracted"))
        field_rows.append(
            f"""<div class="field-row">
              <div class="key">{html.escape(key.replace('_', ' '))}</div>
              <div class="val">{display}</div>
              <div class="chip">{provenance}</div>
            </div>"""
        )
    fields_html = "".join(field_rows) or '<p class="muted">No extracted fields yet.</p>'

    if lines:
        line_rows = []
        for line in lines:
            amount = _format_money(line.get("amount"))
            desc = html.escape(str(line.get("description") or "—"))
            category = html.escape(str(line.get("category") or "unclassified"))
            line_rows.append(
                f"<tr><td>{desc}</td><td class='muted'>{category}</td><td>{amount}</td></tr>"
            )
        lines_html = (
            "<table><thead><tr><th>Description</th><th>Category</th><th>Amount</th></tr></thead>"
            f"<tbody>{''.join(line_rows)}</tbody></table>"
        )
    else:
        lines_html = '<p class="muted">No bill lines extracted.</p>'

    flag_html_parts = []
    for flag in flags:
        check = html.escape(str(flag.get("check_id") or "review"))
        severity = html.escape(str(flag.get("severity") or "review"))
        flag_html_parts.append(
            f"<li><strong>{check.replace('_', ' ')}</strong>"
            f"<div class='muted'>Severity: {severity}</div></li>"
        )
    flags_html = (
        f"<ul class='flag-list'>{''.join(flag_html_parts)}</ul>"
        if flag_html_parts
        else '<p class="muted">No open review flags.</p>'
    )

    step_parts = []
    for step in steps[:12]:
        rule = html.escape(str(step.get("rule_id") or "step"))
        desc = html.escape(str(step.get("line_description") or ""))
        output = _format_money(step.get("output"))
        step_parts.append(
            f"<li><strong>{rule.replace('_', ' ')}</strong>"
            f"<div class='muted'>{desc}</div>"
            f"<div>{output}</div></li>"
        )
    steps_html = (
        f"<ul class='calc-list'>{''.join(step_parts)}</ul>"
        if step_parts
        else '<p class="muted">No calculation steps recorded.</p>'
    )

    fraud = result.get("fraud_flags") or []
    fraud_text = ", ".join(html.escape(str(item).replace("_", " ")) for item in fraud) or "None"

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_id} · Starr Claims Copilot</title>
  <style>{_workbench_css()}</style>
</head>
<body>
  <main class="shell">
    <a class="back" href="/">← Back to queue</a>
    <header class="hero-claim">
      <p class="brand-mark" style="font-size:1.35rem;margin-bottom:.85rem">Starr<span style="display:inline;margin-left:.55rem;font-size:.55em;letter-spacing:.08em">Claims Copilot</span></p>
      <h1>{safe_id}</h1>
      <div class="meta-row">
        <span>Policy <strong style="color:var(--ink)">{policy}</strong></span>
        <span class="status {html.escape(str(row.get('status') or ''))}">{status}</span>
      </div>
    </header>

    <aside class="banner" role="note">
      <div>
        <strong>Human review is mandatory</strong>
        Values below are evidence leads for the officer, not verified facts or settlement authority.
      </div>
    </aside>

    <section class="rec-strip" aria-label="Recommendation summary">
      <div class="rec-item"><div class="label">Decision</div><div class="value">{decision}</div></div>
      <div class="rec-item"><div class="label">Payable</div><div class="value">{payable}</div></div>
      <div class="rec-item"><div class="label">Eval flags</div><div class="value" style="font-size:1.15rem;padding-top:.2rem">{fraud_text}</div></div>
    </section>

    <section class="panel section">
      <h2>Extracted fields</h2>
      <div class="fields">{fields_html}</div>
    </section>

    <section class="panel section">
      <h2>Bill lines</h2>
      {lines_html}
    </section>

    <section class="panel section">
      <h2>Review flags</h2>
      {flags_html}
    </section>

    <section class="panel section">
      <h2>Calculation trail</h2>
      {steps_html}
    </section>

    <section class="panel section" aria-labelledby="actions-title">
      <h2 id="actions-title">Officer actions</h2>
      <p class="muted" style="margin-top:-.35rem">Approve, reject, query, or request resubmission. Override requires a senior officer or admin.</p>
      <form class="actions" id="action-form">
        <div class="action-row">
          <label class="grow">Action
            <select name="action" id="action-select" required>
              <option value="approve">Approve</option>
              <option value="reject">Reject</option>
              <option value="query">Query</option>
              <option value="request_resubmission">Request resubmission</option>
              <option value="override">Override</option>
            </select>
          </label>
          <label class="grow hidden" id="decision-wrap">Override decision
            <select name="decision">
              <option value="approve">Approve</option>
              <option value="partial">Partial</option>
              <option value="reject">Reject</option>
              <option value="query">Query</option>
            </select>
          </label>
          <label class="grow">Payable override
            <input name="payable_amount" inputmode="decimal" placeholder="Optional amount">
          </label>
        </div>
        <label>Reason
          <textarea name="reason" rows="3" placeholder="Required for reject, override, and resubmission"></textarea>
        </label>
        <div class="action-row">
          <button class="btn" type="submit">Submit action</button>
          <p class="error" id="action-error" aria-live="polite"></p>
          <p class="muted" id="action-ok" aria-live="polite"></p>
        </div>
      </form>
    </section>
  </main>
  <script>
  const claimId = {json.dumps(claim_id)};
  const csrfKey = 'starr_csrf';
  const decisionWrap = document.getElementById('decision-wrap');
  const actionSelect = document.getElementById('action-select');
  const actionError = document.getElementById('action-error');
  const actionOk = document.getElementById('action-ok');

  actionSelect.addEventListener('change', () => {{
    decisionWrap.classList.toggle('hidden', actionSelect.value !== 'override');
  }});

  document.getElementById('action-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    actionError.textContent = '';
    actionOk.textContent = '';
    const form = new FormData(event.currentTarget);
    const payload = {{
      action: form.get('action'),
      reason: form.get('reason') || null,
      decision: form.get('action') === 'override' ? form.get('decision') : null,
      payable_amount: form.get('payable_amount') || null,
    }};
    const response = await fetch('/workbench/claims/' + encodeURIComponent(claimId) + '/actions', {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{
        'Content-Type': 'application/json',
        'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '',
      }},
      body: JSON.stringify(payload),
    }});
    if (response.status === 401) {{
      actionError.textContent = 'Session expired. Return to the queue and sign in again.';
      return;
    }}
    if (!response.ok) {{
      const detail = await response.json().catch(() => ({{}}));
      actionError.textContent = detail.detail || ('Action failed (' + response.status + ')');
      return;
    }}
    actionOk.textContent = 'Action recorded. Reloading…';
    window.setTimeout(() => window.location.reload(), 600);
  }});
  </script>
</body>
</html>"""
