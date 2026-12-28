from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4

from fastapi import Cookie, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from copilot import database, soap
from copilot.document_diagnostics import _build_document_diagnostics
from copilot.evaluate import _available_sum_insured, evaluate_claim
from copilot.correctness_eval import evaluate_correctness
from copilot import auth
from copilot.agents.chatbot import ClaimChatbotAgent
from copilot.agents.context import build_claim_context
from copilot.agents.sources import narrative_view
from copilot.llm_handoff import hand_over_to_llm, payload_from_claim
from copilot.ingestion import IntakeError, validate_file_url
from copilot.models import FIELD_NAMES
from copilot.pipeline import extract_document_with_ocr, ocr_storage_json, extraction_document
from copilot import narrative, soap
from copilot.worker import start_worker, stop_worker
from copilot.tracing import claim_span, flush_tracing, set_claim_trace_parent, shutdown_tracing


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    auth.ensure_bootstrap_admin()
    start_worker()
    soap.start_integration()
    yield
    soap.stop_integration()
    stop_worker()
    shutdown_tracing()


app = FastAPI(
    title="Starr Health Claims Copilot",
    version="0.1.0",
    description=(
        "Local-first, officer-reviewed claims recommendation API. "
        "Recommendations are advisory; claim actions require an authenticated officer."
    ),
    openapi_url="/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_tags=[
        {"name": "Authentication", "description": "Login, session, and user administration."},
        {"name": "Health", "description": "Liveness and dependency readiness."},
        {"name": "Evaluation", "description": "Optional evaluation intake and status endpoints."},
        {"name": "Claims", "description": "Claim listing and evaluation operations."},
        {"name": "Workbench", "description": "Authenticated officer claim review and actions."},
        {"name": "Policies", "description": "Policy wording and policy administration."},
        {"name": "Operations", "description": "Operational status and aggregate metrics."},
    ],
    lifespan=lifespan,
)


class EvalClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    policy_number: str = Field(min_length=1, max_length=80)
    files: list[str] = Field(min_length=1)
    network: bool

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


class NetworkStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    network: bool
    reason: str = Field(min_length=1, max_length=1000)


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


def _llm_status() -> str:
    if os.getenv("LLM_MODE", "auto").strip().casefold() in {"disabled", "off", "mock"}:
        return "disabled"
    configured = (
        os.getenv("AZURE_OPENAI_ENDPOINT", "").strip()
        and os.getenv("AZURE_OPENAI_API_KEY", "").strip()
        and os.getenv("AZURE_OPENAI_CHAT_DEPLOYMENT", "").strip()
        == "gpt-4.1-mini"
    )
    return "foundry" if configured else "disabled"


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
    if result.get("claim_type") not in {"inpatient", "daycare"}:
        stored_type = None
        if row.get("details_json"):
            try:
                context = (json.loads(row["details_json"]).get("policy_context") or {})
                stored_type = context.get("claim_type")
            except (ValueError, TypeError, AttributeError):
                stored_type = None
        if stored_type in {"inpatient", "daycare"}:
            result["claim_type"] = stored_type
        else:
            admission = fields.get("admission_date")
            discharge = fields.get("discharge_date")
            result["claim_type"] = (
                "daycare" if admission and discharge and admission == discharge else "inpatient"
            )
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


@app.post("/auth/login", tags=["Authentication"])
def login(request: Request, credentials: LoginRequest, response: Response) -> dict[str, Any]:
    origin = request.headers.get("origin")
    if origin:
        expected = f"{request.url.scheme}://{request.url.netloc}"
        if origin.rstrip("/") != expected.rstrip("/"):
            raise HTTPException(403, "login_origin_invalid")
    user = auth.authenticate(credentials.username, credentials.password, request)
    csrf_token = auth.set_session(response, user["username"])
    return {"username": user["username"], "role": user["role"], "csrf_token": csrf_token}


@app.post("/auth/logout", tags=["Authentication"])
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


@app.get("/auth/session", tags=["Authentication"])
def session_info(user: dict[str, str] = Depends(auth.current_user)) -> dict[str, str]:
    return {
        "username": user["username"],
        "role": user["role"],
        "expires_at": user["expires_at"],
    }


@app.post("/auth/users", status_code=201, tags=["Authentication"])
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


@app.get("/healthz", tags=["Health"])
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
            "llm_mode": _llm_status(),
        }
    except Exception:
        raise HTTPException(503, "local dependencies are not ready")


@app.get("/ops/readiness", tags=["Health"])
def readiness() -> dict[str, Any]:
    return {
        "worker": "in_process_single_worker",
        "soap": os.getenv("SOAP_MODE", "mock"),
        "soap_simulated": os.getenv("SOAP_MODE", "mock") == "mock",
        "eval_hook_enabled": _eval_enabled(),
        "llm": _llm_status(),
    }


@app.post("/api/eval/claims", status_code=202, tags=["Evaluation"])
def submit_eval_claim(request: EvalClaimRequest) -> JSONResponse:
    if not _eval_enabled():
        raise HTTPException(404, "not found")
    database.init_db()
    with claim_span(
        "claim.api.intake",
        request.claim_id,
        attributes={"claim.files.count": len(request.files), "claim.network": request.network},
    ) as span:
        now = database.utcnow()
        db = database.connect()
        try:
            db.execute(
                """INSERT INTO claims(
                    claim_id, policy_number, file_urls, status, network_status,
                    network_status_source, created_at, updated_at
                ) VALUES (?, ?, ?, 'queued', ?, 'test_hook', ?, ?)""",
                (
                    request.claim_id,
                    request.policy_number,
                    json.dumps(request.files),
                    int(request.network),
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
        set_claim_trace_parent(request.claim_id, span)
    return JSONResponse(
        status_code=202,
        content={
            "status_url": (
                f"{_public_base_url()}/api/eval/claims/{request.claim_id}/status"
            )
        },
    )


@app.get("/api/eval/claims/{claim_id}/status", tags=["Evaluation"])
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
    if not result or set(result) != {"decision", "payable_amount", "fields", "fraud_flags", "claim_type"}:
        raise HTTPException(500, "incomplete_recommendation")
    if set(result["fields"]) != set(FIELD_NAMES):
        raise HTTPException(500, "incomplete_field_set")
    if result["decision"] not in {"approve", "partial", "reject", "query"}:
        raise HTTPException(500, "invalid_decision_value")
    if result["claim_type"] not in {"inpatient", "daycare"}:
        raise HTTPException(500, "invalid_claim_type")
    if not set(result["fraud_flags"]).issubset(
        {"duplicate_bill", "impossible_dates", "total_mismatch", "name_age_mismatch"}
    ):
        raise HTTPException(500, "invalid_fraud_flag")
    return _decimal_json_response({"status": "ready", "result": result})


@app.get("/api/claims", tags=["Claims"])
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


def _reevaluate_stored_claim(claim_id: str, actor: str) -> dict[str, Any]:
    trace_started_ns = time.time_ns()
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    if claim.get("status") not in {"ready", "awaiting_resubmission"}:
        raise HTTPException(409, "claim_not_reviewable")
    if soap.claim_payment_state(claim_id)["may_have_been_sent"]:
        raise HTTPException(409, "payment_may_have_been_sent")
    db = database.connect()
    try:
        file_rows = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM stored_files WHERE claim_id = ? ORDER BY created_at",
                (claim_id,),
            ).fetchall()
        ]
    finally:
        db.close()

    documents: list[dict[str, Any]] = []
    hashes: list[str] = []
    for row in file_rows:
        path = Path(row["object_path"])
        if not path.is_file():
            continue
        ocr_doc, classification = extract_document_with_ocr(path)
        hashes.append(row["sha256"])
        stored_pages = [p.as_dict() for p in ocr_doc.pages]
        documents.append(extraction_document(row, stored_pages, classification))
        stored_ocr_json = ocr_storage_json(ocr_doc)
        db = database.connect()
        try:
            db.execute(
                "UPDATE stored_files SET classification = ?, text_content = ?, page_count = ? WHERE file_id = ?",
                (classification, stored_ocr_json, max(1, len(ocr_doc.pages)), row["file_id"]),
            )
            db.commit()
        finally:
            db.close()

    files_meta = [
        {
            "file_id": d["file_id"],
            "filename": d["filename"],
            "sha256": d["sha256"],
            "classification": d["classification"],
            "page_count": d["page_count"],
            "prompt_injection": d.get("prompt_injection"),
            "object_path": d["object_path"],
        }
        for d in documents
    ]
    result, details, decision = evaluate_claim(
        claim_id,
        str(claim["policy_number"]),
        documents,
        hashes,
        files=files_meta,
        network_status=(bool(claim["network_status"]) if claim.get("network_status") is not None else None),
        network_status_source=claim.get("network_status_source"),
    )
    details["correctness_evaluation"] = evaluate_correctness(
        claim_id, result, details, trace_since_ns=trace_started_ns
    )
    facts_line_count = len(details.get("lines") or [])
    now = database.utcnow()
    db = database.connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT status FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if not current or current["status"] not in {"ready", "awaiting_resubmission"}:
            raise HTTPException(409, "claim_not_reviewable")
        if soap.claim_payment_state(claim_id, db=db)["may_have_been_sent"]:
            raise HTTPException(409, "payment_may_have_been_sent")
        db.execute(
            """UPDATE claims SET status = 'ready', result_json = ?, details_json = ?,
               error_code = NULL, updated_at = ?, recommendation_at = ?
               WHERE claim_id = ?""",
            (
                json.dumps(result, ensure_ascii=False, default=str),
                json.dumps(details, ensure_ascii=False, default=str),
                now,
                now,
                claim_id,
            ),
        )
        db.commit()
    finally:
        db.close()
    database.append_audit(
        claim_id,
        actor,
        "reevaluated",
        {"file_count": len(documents), "line_count": facts_line_count, "decision": decision.decision},
    )
    return {
        "claim_id": claim_id,
        "status": "ready",
        "decision": decision.decision,
        "line_count": facts_line_count,
    }


class ClaimChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=2000)


class ClaimChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1000)
    history: list[ClaimChatTurn] = Field(default_factory=list, max_length=6)
    language: Literal["auto", "en", "hi"] = "auto"


@app.post("/workbench/claims/{claim_id}/chat", tags=["Workbench"])
def workbench_claim_chat(
    request: Request,
    claim_id: str,
    body: ClaimChatRequest,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    if not database.claim_record(claim_id):
        raise HTTPException(404, "claim_not_found")
    try:
        claim_context = build_claim_context(
            claim_id,
            audience="officer",
            language=body.language,
        )
    except ValueError as exc:
        if str(exc).startswith("claim_not_found:"):
            raise HTTPException(404, "claim_not_found") from exc
        raise
    with claim_span("claim.ai.chat_correctness", claim_id) as span:
        reply = ClaimChatbotAgent().answer(
            claim_context,
            body.question,
            history=[turn.model_dump() for turn in body.history],
            language=body.language,
        )
        correctness = reply.get("correctness") or {}
        span.set_attribute("correctness.status", str(correctness.get("status") or "not_evaluated"))
        span.set_attribute("correctness.validator", str(correctness.get("method") or "unknown"))
        span.set_attribute("correctness.checks.total", len(correctness.get("checks") or []))
        if correctness.get("status") == "passed":
            span.set_attribute("correctness.checks.passed", len(correctness.get("checks") or []))
        if correctness.get("llm_candidate"):
            span.set_attribute("correctness.llm_candidate", str(correctness["llm_candidate"]))
    return {"claim_id": claim_id, **reply}


@app.post("/workbench/claims/{claim_id}/generate-summary", tags=["Workbench"])
def workbench_generate_claim_summary(
    request: Request,
    claim_id: str,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    row = database.claim_record(claim_id)
    if not row:
        raise HTTPException(404, "claim_not_found")
    result = _result_from_row(row) or {}
    details = json.loads(row["details_json"]) if row.get("details_json") else {}
    payload = payload_from_claim(result, details)
    with claim_span("claim.ai.summary_correctness", claim_id) as span:
        handoff = hand_over_to_llm(payload)
        llm_result = handoff.get("llm_result") or {}
        span.set_attribute(
            "correctness.status",
            "passed" if llm_result.get("status") == "ok" else "failed" if llm_result.get("status") == "rejected" else "not_evaluated",
        )
        span.set_attribute("correctness.validator", "deterministic_adjudication_validator")
        span.set_attribute("correctness.checks.total", 5)
        if llm_result.get("status") == "ok":
            span.set_attribute("correctness.checks.passed", 5)
        elif llm_result.get("status") != "rejected":
            span.set_attribute("correctness.checks.run", 0)
        span.set_attribute("llm.status", str(llm_result.get("status") or "unknown"))
    details["adjudication_payload"] = payload.as_dict()
    details["llm_handoff"] = handoff
    db = database.connect()
    try:
        db.execute(
            "UPDATE claims SET details_json = ?, updated_at = ? WHERE claim_id = ?",
            (json.dumps(details, ensure_ascii=False, default=str), database.utcnow(), claim_id),
        )
        db.commit()
    finally:
        db.close()
    llm_result = handoff.get("llm_result") or {}
    database.append_audit(
        claim_id,
        user["username"],
        "claim_language_generated",
        {
            "status": llm_result.get("status"),
            "error": llm_result.get("error"),
            "model": llm_result.get("model"),
        },
    )
    response = llm_result.get("response") if llm_result.get("status") == "ok" else None
    return {
        "claim_id": claim_id,
        "status": llm_result.get("status"),
        "error": llm_result.get("error"),
        "diagnostic": llm_result.get("diagnostic"),
        "model": llm_result.get("model"),
        "response": response,
        "correctness": {
            "status": "passed" if llm_result.get("status") == "ok" else "failed" if llm_result.get("status") == "rejected" else "not_evaluated",
            "method": "deterministic_adjudication_validator",
            "checks": ["decision_unchanged", "payable_amount_unchanged", "reason_codes_unchanged", "no_unsupported_numbers", "no_unsupported_reason_codes"],
            "error": llm_result.get("error"),
        },
    }


@app.post("/workbench/claims/{claim_id}/reevaluate", tags=["Workbench"])
def workbench_reevaluate_claim(
    request: Request,
    claim_id: str,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    return _reevaluate_stored_claim(claim_id, user["username"])


@app.post("/workbench/claims/{claim_id}/network-status", tags=["Workbench"])
def workbench_set_network_status(
    request: Request,
    claim_id: str,
    body: NetworkStatusUpdate,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    if claim.get("status") not in {"ready", "awaiting_resubmission"}:
        raise HTTPException(409, "network_status_requires_reviewable_claim")
    if soap.claim_payment_state(claim_id)["may_have_been_sent"]:
        raise HTTPException(409, "payment_may_have_been_sent")
    prior_status = claim.get("network_status")
    db = database.connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT status FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        if not current or current["status"] not in {"ready", "awaiting_resubmission"}:
            raise HTTPException(409, "network_status_requires_reviewable_claim")
        if soap.claim_payment_state(claim_id, db=db)["may_have_been_sent"]:
            raise HTTPException(409, "payment_may_have_been_sent")
        details = json.loads(claim["details_json"]) if claim.get("details_json") else {}
        policy_context = details.setdefault("policy_context", {})
        policy_context["network_status"] = body.network
        policy_context["network_status_source"] = "officer"
        policy_context.setdefault("sources", {})["network_status"] = "officer"
        db.execute(
            "UPDATE claims SET network_status = ?, network_status_source = ? WHERE claim_id = ?",
            (int(body.network), "officer", claim_id),
        )
        db.execute(
            "UPDATE claims SET details_json = ? WHERE claim_id = ?",
            (json.dumps(details, ensure_ascii=False, default=str), claim_id),
        )
        db.commit()
    finally:
        db.close()
    database.append_audit(
        claim_id,
        user["username"],
        "network_status_updated",
        {
            "prior": bool(prior_status) if prior_status is not None else None,
            "network": body.network,
            "hospital": (details.get("policy_context") or {}).get("hospital"),
            "reason": body.reason.strip(),
        },
    )
    return _reevaluate_stored_claim(claim_id, user["username"])


@app.post("/workbench/claims/{claim_id}/files/upload", tags=["Workbench"])
async def workbench_add_claim_files(
    request: Request,
    claim_id: str,
    files: list[UploadFile] = File(...),
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    if claim.get("status") not in {"ready", "awaiting_resubmission"} or soap.claim_payment_state(claim_id)["may_have_been_sent"]:
        raise HTTPException(409, "payment_or_decision_locks_files")
    max_bytes = int(os.getenv("MAX_FILE_BYTES", "25000000"))
    root = Path(os.getenv("DATA_DIR", "data")).resolve() / "objects" / claim_id
    root.mkdir(parents=True, exist_ok=True)
    now = database.utcnow()
    added = 0
    db = database.connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT status FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        if not current or current["status"] not in {"ready", "awaiting_resubmission"} or soap.claim_payment_state(claim_id, db=db)["may_have_been_sent"]:
            raise HTTPException(409, "payment_or_decision_locks_files")
        for upload in files:
            raw_name = Path(upload.filename or "document.bin").name
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)[:100] or "document.bin"
            data = await upload.read()
            if not data or len(data) > max_bytes:
                raise HTTPException(422, "invalid_file_size")
            if not (
                data.startswith(b"%PDF-")
                or data.startswith(b"\xff\xd8\xff")
                or data.startswith(b"\x89PNG\r\n\x1a\n")
            ):
                raise HTTPException(422, "file_signature_not_supported")
            file_hash = hashlib.sha256(data).hexdigest()
            exists = db.execute(
                "SELECT 1 FROM stored_files WHERE claim_id = ? AND sha256 = ?",
                (claim_id, file_hash),
            ).fetchone()
            if exists:
                continue
            file_id = uuid.uuid4().hex
            final_path = root / f"{file_id}-{safe_name}"
            final_path.write_bytes(data)
            media_type = (
                "application/pdf"
                if data.startswith(b"%PDF-")
                else "image/png"
                if data.startswith(b"\x89PNG\r\n\x1a\n")
                else "image/jpeg"
            )
            db.execute(
                """INSERT INTO stored_files(
                    file_id, claim_id, filename, object_path, sha256, media_type,
                    classification, text_content, page_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'unknown', '', 1, ?)""",
                (file_id, claim_id, safe_name, str(final_path), file_hash, media_type, now),
            )
            added += 1
        db.commit()
    finally:
        db.close()
    res = _reevaluate_stored_claim(claim_id, user["username"])
    res["added_files"] = added
    return res


@app.post("/workbench/claims/{claim_id}/policy", tags=["Workbench"])
def workbench_update_claim_policy(
    request: Request,
    claim_id: str,
    policy_number: str = Form(...),
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    clean_policy = policy_number.strip()[:120]
    if not clean_policy:
        raise HTTPException(422, "policy_number_required")
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    if claim.get("status") not in {"ready", "awaiting_resubmission"} or soap.claim_payment_state(claim_id)["may_have_been_sent"]:
        raise HTTPException(409, "payment_or_decision_locks_policy")
    db = database.connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT status FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        if not current or current["status"] not in {"ready", "awaiting_resubmission"} or soap.claim_payment_state(claim_id, db=db)["may_have_been_sent"]:
            raise HTTPException(409, "payment_or_decision_locks_policy")
        db.execute(
            "UPDATE claims SET policy_number = ?, updated_at = ? WHERE claim_id = ?",
            (clean_policy, database.utcnow(), claim_id),
        )
        db.commit()
    finally:
        db.close()
    database.append_audit(claim_id, user["username"], "policy_changed", {"policy_number": clean_policy})
    return _reevaluate_stored_claim(claim_id, user["username"])


@app.post("/workbench/policies/upload", tags=["Policies"])
async def workbench_upload_policy(
    request: Request,
    file: UploadFile = File(...),
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> JSONResponse:
    auth.require_csrf(request, user, x_csrf_token)
    raw_name = Path(file.filename or "policy.pdf").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)[:100]
    if not safe_name.casefold().endswith(".pdf"):
        safe_name += ".pdf"
    data = await file.read()
    if not data or not data.startswith(b"%PDF-"):
        raise HTTPException(422, "valid_pdf_required")
    policies_dir = Path(__file__).resolve().parent.parent / "policies"
    policies_dir.mkdir(parents=True, exist_ok=True)
    target = policies_dir / safe_name
    if target.exists() and hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(data).digest():
        raise HTTPException(409, "policy_filename_already_contains_different_content")
    if not target.exists():
        target.write_bytes(data)
    return JSONResponse(status_code=201, content={"id": target.stem, "filename": target.name})


@app.get("/workbench/policies", tags=["Policies"])
def workbench_policies(
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> list[dict[str, str]]:
    policies_dir = Path(__file__).resolve().parent.parent / "policies"
    if not policies_dir.is_dir():
        return []
    return [
        {"id": pdf.stem, "filename": pdf.name}
        for pdf in sorted(policies_dir.glob("*.pdf"))
    ]


@app.post("/workbench/claims/upload", tags=["Workbench"])
async def workbench_upload_claim(
    request: Request,
    claim_id: str = Form(...),
    policy_number: str = Form(...),
    files: list[UploadFile] = File(...),
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(
        auth.require_roles("officer", "senior_officer", "admin")
    ),
) -> JSONResponse:
    auth.require_csrf(request, user, x_csrf_token)
    clean_id = re.sub(r"[^A-Za-z0-9._-]", "_", claim_id.strip())[:80]
    clean_policy = policy_number.strip()[:120]
    if not clean_id or not clean_policy:
        raise HTTPException(422, "claim_id_and_policy_required")
    if not files:
        raise HTTPException(422, "at_least_one_file_required")

    max_bytes = int(os.getenv("MAX_FILE_BYTES", "25000000"))
    root = Path(os.getenv("DATA_DIR", "data")).resolve() / "objects" / clean_id
    root.mkdir(parents=True, exist_ok=True)
    with claim_span(
        "claim.api.manual_upload",
        clean_id,
        attributes={"claim.files.count": len(files)},
    ) as intake_span:
        set_claim_trace_parent(clean_id, intake_span)
    now = database.utcnow()
    db = database.connect()
    try:
        db.execute(
            """INSERT INTO claims(
                claim_id, policy_number, file_urls, status, created_at, updated_at
            ) VALUES (?, ?, '[]', 'processing', ?, ?)""",
            (clean_id, clean_policy, now, now),
        )
        documents: list[dict[str, Any]] = []
        hashes: list[str] = []
        for upload in files:
            raw_name = Path(upload.filename or "document.bin").name
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)[:100] or "document.bin"
            data = await upload.read()
            if not data:
                raise HTTPException(422, "empty_file")
            if len(data) > max_bytes:
                raise HTTPException(422, "file_too_large")
            if not (
                data.startswith(b"%PDF-")
                or data.startswith(b"\xff\xd8\xff")
                or data.startswith(b"\x89PNG\r\n\x1a\n")
            ):
                raise HTTPException(422, "file_signature_not_supported")
            file_hash = hashlib.sha256(data).hexdigest()
            if file_hash in hashes:
                continue
            hashes.append(file_hash)
            file_id = uuid.uuid4().hex
            final_path = root / f"{file_id}-{safe_name}"
            final_path.write_bytes(data)
            media_type = (
                "application/pdf"
                if data.startswith(b"%PDF-")
                else "image/png"
                if data.startswith(b"\x89PNG\r\n\x1a\n")
                else "image/jpeg"
            )
            with claim_span(
                "claim.document.extract_ocr",
                clean_id,
                attributes={"document.index": len(documents) + 1, "document.media_type": media_type},
                continue_from_intake=True,
            ) as trace_span:
                ocr_doc, classification = extract_document_with_ocr(final_path)
                trace_span.set_attribute("document.classification", str(classification))
                trace_span.set_attribute("document.pages", len(ocr_doc.pages))
            db.execute(
                """INSERT INTO stored_files(
                    file_id, claim_id, filename, object_path, sha256, media_type,
                    classification, text_content, page_count, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    file_id,
                    clean_id,
                    safe_name,
                    str(final_path),
                    file_hash,
                    media_type,
                    classification,
                    ocr_storage_json(ocr_doc),
                    max(1, len(ocr_doc.pages)),
                    now,
                ),
            )
            documents.append(extraction_document(
                {"file_id": file_id, "filename": safe_name, "sha256": file_hash, "object_path": str(final_path)},
                [p.as_dict() for p in ocr_doc.pages], classification))
        db.commit()
    except sqlite3.IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "claim_id_already_exists") from exc
    except HTTPException:
        db.rollback()
        raise
    finally:
        db.close()

    files_meta = [
        {
            "file_id": d["file_id"],
            "filename": d["filename"],
            "sha256": d["sha256"],
            "classification": d["classification"],
            "page_count": d["page_count"],
            "object_path": d["object_path"],
        }
        for d in documents
    ]
    result, details, decision = evaluate_claim(
        clean_id,
        clean_policy,
        documents,
        hashes,
        files=files_meta,
        continue_from_intake=True,
    )
    db = database.connect()
    try:
        db.execute(
            """UPDATE claims SET status = 'ready', result_json = ?, details_json = ?,
               error_code = NULL, updated_at = ?, recommendation_at = ?
               WHERE claim_id = ?""",
            (
                json.dumps(result, ensure_ascii=False, default=str),
                json.dumps(details, ensure_ascii=False, default=str),
                database.utcnow(),
                database.utcnow(),
                clean_id,
            ),
        )
        db.commit()
    finally:
        db.close()
    database.append_audit(
        clean_id,
        user["username"],
        "manual_upload",
        {"file_count": len(documents), "policy_number": clean_policy},
    )
    return JSONResponse(status_code=201, content={"claim_id": clean_id, "status": "ready"})


@app.get("/workbench/queue", tags=["Workbench"])
def workbench_queue(
    status: str | None = None,
    policy: str | None = None,
    age_minutes: int | None = Query(default=None, ge=0),
    sort: Literal["oldest", "newest"] = "oldest",
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> list[dict[str, Any]]:
    stuck_minutes = int(os.getenv("QUEUE_STUCK_MINUTES", "15"))
    now_ts = datetime.now(timezone.utc).timestamp()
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
            deadline = now_ts - age_minutes * 60
            clauses.append("julianday(created_at) <= julianday(?)")
            params.append(datetime.fromtimestamp(deadline, timezone.utc).isoformat())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        direction = "DESC" if sort == "newest" else "ASC"
        rows = db.execute(
            f"""SELECT claim_id, policy_number, status, created_at, updated_at,
                       recommendation_at, error_code, result_json, details_json
                FROM claims{where} ORDER BY created_at {direction}""",
            params,
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            result = json.loads(item.pop("result_json") or "{}")
            details = json.loads(item.pop("details_json") or "{}")
            created_at = item.get("created_at")
            updated_at = item.get("updated_at") or created_at
            age_min = 0
            try:
                age_min = max(0, int((now_ts - datetime.fromisoformat(str(updated_at)).timestamp()) // 60))
            except ValueError:
                age_min = 0
            st = str(item.get("status") or "")
            is_stuck = st == "failed" or (st in {"queued", "processing"} and age_min >= stuck_minutes)
            flags = details.get("flags") or []
            fields_map = details.get("fields") or {}
            conf_values = [
                float(v["confidence"])
                for v in fields_map.values()
                if isinstance(v, dict) and isinstance(v.get("confidence"), (int, float))
            ]
            avg_conf = round(sum(conf_values) / len(conf_values), 3) if conf_values else None
            page_quality = details.get("page_quality") or []
            low_pages = sum(1 for p in page_quality if isinstance(p, dict) and p.get("band") in {"low", "review"})
            needs_review = (
                st in {"review", "awaiting_resubmission"}
                or bool(flags)
                or low_pages > 0
                or (avg_conf is not None and avg_conf < 0.65)
            )
            if is_stuck:
                bucket = "stuck"
            elif st in {"queued", "processing"}:
                bucket = "pending"
            elif st == "decided":
                bucket = "decided"
            elif needs_review:
                bucket = "needs_review"
            else:
                bucket = "ready"
            ctx_map = details.get("policy_context") or {}
            res_fields = result.get("fields") or {}
            item["age_minutes"] = age_min
            item["is_stuck"] = is_stuck
            item["bucket"] = bucket
            item["needs_review"] = needs_review
            item["flag_count"] = len(flags)
            item["avg_confidence"] = avg_conf
            item["patient_name"] = res_fields.get("patient_name") or ctx_map.get("member_name")
            item["member_age"] = ctx_map.get("member_age")
            item["diagnosis"] = res_fields.get("diagnosis")
            item["total_billed"] = res_fields.get("total_billed")
            item["hospital"] = ctx_map.get("hospital")
            item["plan_name"] = ctx_map.get("plan_name")
            item["flag_types"] = sorted({str(f.get("check_id")) for f in flags if isinstance(f, dict) and f.get("check_id")})
            item["open_items"] = len(flags) + sum(
                1 for r in (details.get("reason_codes") or [])
                if str(r).startswith("POLICY_CONTEXT_UNAVAILABLE")
            )
            item["low_quality_pages"] = low_pages
            item["decision"] = result.get("decision")
            item["payable_amount"] = result.get("payable_amount")
            items.append(item)
        return items
    finally:
        db.close()


@app.get("/workbench/core/status", tags=["Workbench"])
def workbench_core_status(
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    summary = soap.core_status_summary()
    summary["policies_synced"] = summary.get("policies_found", 0)
    summary["accepted"] = summary.get("accepted", 0)
    summary["failed"] = summary.get("failed", 0) + summary.get("discrepancies", 0)
    return summary


@app.get("/workbench/claims/{claim_id}/trace", tags=["Workbench"])
def workbench_claim_trace(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    if not database.claim_record(claim_id):
        raise HTTPException(404, "claim_not_found")
    flush_tracing()
    return {"claim_id": claim_id, "spans": database.trace_for(claim_id)}


@app.get("/workbench/claims/{claim_id}", tags=["Workbench"])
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
    result = _result_from_row(row)
    narr = None
    if result and details:
        full_n = narrative.build_narrative(claim_id, row["policy_number"], result, details)
        handoff = details.get("llm_handoff") or {}
        handoff_result = handoff.get("llm_result") or {}
        generated = (
            handoff_result.get("response")
            if handoff_result.get("status") == "ok"
            else None
        )
        llm_generated = isinstance(generated, dict) and all(
            isinstance(generated.get(key), str)
            for key in (
                "executive_summary_en",
                "executive_summary_hi",
                "notice_en",
                "notice_hi",
            )
        )
        if llm_generated and isinstance(generated, dict):
            full_n["generation_source"] = "gpt-4.1-mini"
            full_n["executive"]["paragraphs"] = [
                generated["executive_summary_en"]
            ]
            full_n["notice"]["en"]["paragraphs"] = [
                generated["notice_en"]
            ]
            full_n["notice"]["hi"]["paragraphs"] = [
                generated["notice_hi"]
            ]
        narr = {
            "generation_source": full_n["generation_source"],
            "executive": full_n["executive"],
            "notice": full_n["notice"],
            "issues": full_n["issues"],
            "summary_hi": (
                generated["executive_summary_hi"]
                if llm_generated and isinstance(generated, dict)
                and isinstance(generated.get("executive_summary_hi"), str)
                else None
            ),
            "clause_explanations": (
                generated.get("clause_explanations", [])
                if llm_generated and isinstance(generated, dict)
                else []
            ),
        }
    policy_info = (details or {}).get("policy")
    if isinstance(policy_info, dict):
        plan = str(policy_info.get("plan") or "").casefold()
        version = str(policy_info.get("version") or "").rsplit("/", 1)[-1].casefold()
        if plan in {"smart", "family", "senior"} and version in {"v1", "v2"}:
            policy_info["wording_url"] = (
                f"/workbench/claims/{quote(claim_id, safe='')}/policy-wording"
            )
    from copilot.agents import sources as agent_sources
    reason_labels = {
        c: agent_sources.reason_label(str(c))
        for c in ((details or {}).get("reason_codes") or [])
    }
    return _decimal_json_response({
        "claim_id": claim_id,
        "policy_number": row["policy_number"],
        "status": row["status"],
        "result": result,
        "details": details,
        "narrative": narr,
        "reason_labels": reason_labels,
        "document_diagnostics": _build_document_diagnostics(
            claim_id, (details or {}).get("files") or [],
            (details or {}).get("fields") or {}, (details or {}).get("lines") or [],
        ),
        "audit": database.audit_for(claim_id),
        "soap_simulated": os.getenv("SOAP_MODE", "mock") == "mock",
    })


@app.post("/workbench/claims/{claim_id}/actions", tags=["Workbench"])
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
    if action.action == "approve" and os.getenv("SOAP_MODE", "mock").casefold() not in {"mock", "http"}:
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

    if action.action in {"accept_field", "correct_field"}:
        db = database.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT status FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
            if not current or soap.claim_payment_state(claim_id, db=db)["may_have_been_sent"]:
                raise HTTPException(409, "payment_may_have_been_sent")
            if updated_result is not None:
                db.execute("UPDATE claims SET result_json=? WHERE claim_id=?", (json.dumps(updated_result, ensure_ascii=False, default=str), claim_id))
            db.execute("UPDATE claims SET details_json=?, status='ready', updated_at=? WHERE claim_id=?", (json.dumps(updated_details, ensure_ascii=False), database.utcnow(), claim_id))
            db.execute("INSERT INTO audit_events(claim_id,actor,action,payload_json,created_at) VALUES (?,?,?,?,?)", (claim_id, user["username"], action.action, json.dumps(payload, default=str), database.utcnow()))
            db.commit()
        finally:
            db.close()
        return {"claim_id": claim_id, "action": action.action, "submission": None}

    submits_payment = action.action == "approve" or (action.action == "override" and decision in {"approve", "partial"})
    if submits_payment:
        assert updated_result is not None
        payable = updated_result.get("payable_amount")
        if payable is None:
            raise HTTPException(422, "defensible_payable_amount_required")
        payable = Decimal(str(payable)).quantize(Decimal("0.01"))
        amount_text = format(payable, "f")
        db = database.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
            if not current:
                raise HTTPException(404, "claim_not_found")
            payment_state = soap.claim_payment_state(claim_id, db=db)
            risky_rows = [
                row for row in payment_state["submissions"]
                if row.get("status") in {"pending", "failed"}
                or (row.get("status") == "accepted" and str(row.get("core_status") or "").upper() != "REJECTED")
            ]
            if risky_rows and any(
                str(row.get("decision", "")).casefold() != decision.casefold()
                or Decimal(str(row.get("payable_amount") or "0")).quantize(Decimal("0.01")) != payable
                for row in risky_rows
            ):
                raise HTTPException(409, "a_different_payment_may_already_have_been_sent")

            current_details = json.loads(current["details_json"] or "{}")
            context = current_details.get("policy_context") or {}
            admission = (updated_result.get("fields") or {}).get("admission_date")
            if isinstance(admission, dict):
                admission = admission.get("value")
            core = db.execute(
                "SELECT lookup_status, start_date, sum_insured FROM core_policies WHERE upper(trim(policy_number)) = upper(trim(?))",
                (current["policy_number"],),
            ).fetchone()
            if not core or core["lookup_status"] != "found" or not core["start_date"] or not core["sum_insured"]:
                raise HTTPException(409, "remaining_sum_insured_unverified")
            available = _available_sum_insured(
                current["policy_number"], core["start_date"], core["sum_insured"],
                admission_date=str(admission or ""), claim_id=claim_id, db=db,
            )
            if available is None:
                raise HTTPException(409, "remaining_sum_insured_unverified")
            if payable > available:
                raise HTTPException(409, "payable_exceeds_remaining_sum_insured")

            submission = soap.submit(claim_id, decision, amount_text, db=db)
            db.execute(
                "UPDATE claims SET result_json=?, status='decided', updated_at=? WHERE claim_id=?",
                (json.dumps(updated_result, ensure_ascii=False, default=str), database.utcnow(), claim_id),
            )
            now = database.utcnow()
            db.execute(
                "INSERT INTO audit_events(claim_id,actor,action,payload_json,created_at) VALUES (?,?,?,?,?)",
                (claim_id, user["username"], action.action, json.dumps(payload, default=str), now),
            )
            db.execute(
                "INSERT INTO audit_events(claim_id,actor,action,payload_json,created_at) VALUES (?,?,?,?,?)",
                (claim_id, user["username"], "core_submission", json.dumps({
                    "simulated": submission.get("simulated"),
                    "status": submission.get("status"),
                    "correlation_id": submission.get("correlation_id"),
                    "idempotency_key": submission.get("idempotency_key"),
                    "reused": submission.get("reused", False),
                }), now),
            )
            db.commit()
        finally:
            db.close()
        return {"claim_id": claim_id, "action": action.action, "submission": submission}

    submission = None
    payment_state = soap.claim_payment_state(claim_id)
    if payment_state["may_have_been_sent"] and action.action in {"accept_field", "correct_field"}:
        raise HTTPException(409, "payment_may_have_been_sent")
    payment_not_recalled = (
        payment_state["may_have_been_sent"]
        and user["role"] in {"senior_officer", "admin"}
        and (action.action == "reject" or (action.action == "override" and decision == "reject"))
    )
    if payment_not_recalled:
        payload["payment_not_recalled"] = True
    database.append_audit(claim_id, user["username"], action.action, payload)
    if payment_not_recalled:
        database.append_audit(
            claim_id,
            user["username"],
            "payment_not_recalled_after_core_submission",
            {"decision": "reject", "money_recalled": False},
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


@app.get("/workbench/claims/{claim_id}/files/{file_id}", tags=["Workbench"])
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


@app.get("/workbench/claims/{claim_id}/policy-wording", tags=["Policies"])
def workbench_policy_wording(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> FileResponse:
    claim = database.claim_record(claim_id)
    if not claim:
        raise HTTPException(404, "claim_not_found")
    details = json.loads(claim.get("details_json") or "{}")
    policy_info = details.get("policy") or {}
    plan = str(policy_info.get("plan") or "").casefold()
    version = str(policy_info.get("version") or "").rsplit("/", 1)[-1].casefold()
    if plan not in {"smart", "family", "senior"} or version not in {"v1", "v2"}:
        raise HTTPException(404, "policy_wording_not_available")
    path = (
        Path(__file__).resolve().parent.parent
        / "policies" / plan / version / "wording.pdf"
    ).resolve()
    policies_root = (Path(__file__).resolve().parent.parent / "policies").resolve()
    if policies_root not in path.parents or not path.is_file():
        raise HTTPException(404, "policy_wording_not_available")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"Starr_{plan.title()}_Policy_Wording_{version}.pdf",
        content_disposition_type="inline",
    )


@app.get("/workbench/claims/{claim_id}/reconciliation", tags=["Workbench"])
def workbench_reconciliation(
    claim_id: str,
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    if not database.claim_record(claim_id):
        raise HTTPException(404, "claim_not_found")
    result = soap.reconcile(claim_id)
    return result or {"claim_id": claim_id, "status": "not_submitted"}


@app.get("/workbench/metrics", tags=["Operations"])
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


# The React application is served separately. The old renderer can be enabled
# temporarily for compatibility with existing deployments.
if os.getenv("CLAIMLENS_LEGACY_UI", "").lower() in {"1", "true", "yes"}:
    from copilot import legacy_workbench  # noqa: F401
else:
    @app.get("/")
    def api_root() -> dict[str, str]:
        return {"service": "ClaimLens API", "documentation": "/docs"}
