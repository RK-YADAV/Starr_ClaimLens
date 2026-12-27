from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Cookie, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from copilot import database, soap
from copilot.evaluate import _available_sum_insured, evaluate_claim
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    database.init_db()
    auth.ensure_bootstrap_admin()
    start_worker()
    soap.start_integration()
    yield
    soap.stop_integration()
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
            "llm_mode": _llm_status(),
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
        "llm": _llm_status(),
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


def _reevaluate_stored_claim(claim_id: str, actor: str) -> dict[str, Any]:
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


@app.post("/workbench/claims/{claim_id}/chat")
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
    reply = ClaimChatbotAgent().answer(
        claim_context,
        body.question,
        history=[turn.model_dump() for turn in body.history],
        language=body.language,
    )
    return {"claim_id": claim_id, **reply}


@app.post("/workbench/claims/{claim_id}/generate-summary")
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
    handoff = hand_over_to_llm(payload)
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
    }


@app.post("/workbench/claims/{claim_id}/reevaluate")
def workbench_reevaluate_claim(
    request: Request,
    claim_id: str,
    x_csrf_token: str | None = Header(default=None),
    user: dict[str, str] = Depends(auth.require_roles("officer", "senior_officer", "admin")),
) -> dict[str, Any]:
    auth.require_csrf(request, user, x_csrf_token)
    return _reevaluate_stored_claim(claim_id, user["username"])


@app.post("/workbench/claims/{claim_id}/network-status")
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


@app.post("/workbench/claims/{claim_id}/files/upload")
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


@app.post("/workbench/claims/{claim_id}/policy")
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


@app.post("/workbench/policies/upload")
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


@app.get("/workbench/policies")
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


@app.post("/workbench/claims/upload")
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
            ocr_doc, classification = extract_document_with_ocr(final_path)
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
    result, details, decision = evaluate_claim(clean_id, clean_policy, documents, hashes, files=files_meta)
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


@app.get("/workbench/queue")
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


@app.get("/workbench/core/status")
def workbench_core_status(
    _user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> dict[str, Any]:
    return soap.core_status_summary()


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
/* Modern Workbench Dashboard Additions */
.overview{grid-template-columns:repeat(5,minmax(0,1fr));gap:.75rem;margin:0 0 1.1rem}
.metric-card{
  flex-direction:column;align-items:flex-start;gap:.4rem;cursor:pointer;text-align:left;
  width:100%;font:inherit;transition:transform .15s ease,border-color .15s ease,box-shadow .15s ease
}
.metric-card:hover{transform:translateY(-2px);border-color:rgba(8,127,120,.4);box-shadow:0 8px 20px rgba(24,49,61,.07)}
.metric-card.active{border-color:var(--teal);box-shadow:0 0 0 2px rgba(8,127,120,.18);background:var(--teal-soft)}
.metric-head{display:flex;width:100%;align-items:center;justify-content:space-between;gap:.5rem}
.metric-sub{font-size:.73rem;color:var(--muted)}
.metric-dot.pending{background:#d7a23c}
.metric-dot.stuck{background:#c84349}
.metric-dot.review{background:#d97706}
.metric-dot.ready{background:#19704e}
.metric-dot.all{background:var(--teal)}
.bucket-tabs{display:flex;flex-wrap:wrap;gap:.4rem;margin:0 0 .9rem}
.tab-pill{
  appearance:none;border:1px solid var(--line);background:#fff;color:var(--muted);
  border-radius:999px;padding:.32rem .75rem;font:inherit;font-size:.8rem;font-weight:650;
  cursor:pointer;transition:background .15s ease,color .15s ease,border-color .15s ease
}
.tab-pill:hover{border-color:var(--teal);color:var(--teal-deep)}
.tab-pill.active{background:var(--teal);border-color:var(--teal);color:#fff}
.conf-wrap{display:flex;align-items:center;gap:.5rem;min-width:6.5rem}
.conf-bar{flex:1;height:6px;border-radius:999px;background:#e6ecef;overflow:hidden;min-width:3.2rem}
.conf-fill{display:block;height:100%;border-radius:999px;background:var(--teal)}
.conf-fill.low{background:var(--danger)}
.conf-fill.review{background:#d97706}
.conf-fill.good{background:var(--ok)}
.conf-num{font-size:.78rem;font-weight:650;font-variant-numeric:tabular-nums;color:var(--ink);white-space:nowrap}
.detail-note{font-size:.76rem;color:var(--muted);margin-top:.15rem}
.detail-note.danger{color:var(--danger);font-weight:600}
.detail-note.warn{color:var(--warn);font-weight:600}
.status.stuck,.status.failed{background:var(--danger-soft);color:var(--danger)}
.status.pending{background:var(--warn-soft);color:var(--warn)}
.status.needs_review{background:#fff1e0;color:#b45309}
.quality-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:.6rem;margin-top:.75rem}
.quality-card{
  padding:.65rem .75rem;border:1px solid var(--line);border-radius:10px;background:#fbfdfd
}
.quality-card .q-title{font-size:.72rem;font-weight:650;color:var(--muted);text-transform:uppercase}
.quality-card .q-val{font-size:1.05rem;font-weight:750;margin-top:.15rem}
.excerpt{font-size:.78rem;color:var(--muted);margin-top:.2rem;font-style:italic}
.code-pill{
  display:inline-block;font-size:.72rem;font-weight:650;padding:.18rem .5rem;border-radius:6px;
  background:#eef2f4;color:#334155;font-family:ui-monospace,SFMono-Regular,Consolas,monospace
}
.banner.danger{background:var(--danger-soft);border-color:#efc4c6;border-left-color:var(--danger);color:var(--danger)}
.two-col{display:grid;grid-template-columns:1fr 1fr;gap:1.1rem}
@media(max-width:960px){
  .overview{grid-template-columns:repeat(2,minmax(0,1fr))}
  .two-col{grid-template-columns:1fr}
}
@media(max-width:600px){
  .overview{grid-template-columns:1fr}
}
/* Split-Pane Master-Detail Workbench Layout */
.shell-wide{width:min(1440px,calc(100% - 2rem))}
.split-layout{
  display:grid;grid-template-columns:minmax(0,1.2fr) minmax(360px,.95fr);
  gap:1.1rem;align-items:start
}
.detail-panel{position:sticky;top:1rem}
.detail-head{display:flex;justify-content:space-between;align-items:flex-start;gap:.75rem;margin-bottom:.75rem}
.detail-title{margin:0;font-size:1.1rem;font-weight:750;letter-spacing:-.02em}
.detail-sub{font-size:.82rem;color:var(--muted);margin-top:.15rem}
.detail-tabs{display:flex;gap:1.1rem;border-bottom:1px solid var(--line);margin:0 0 .95rem}
.detail-tab{
  appearance:none;border:0;background:transparent;padding:.5rem 0;font:inherit;
  font-size:.84rem;font-weight:650;color:var(--muted);cursor:pointer;
  border-bottom:2px solid transparent;margin-bottom:-1px
}
.detail-tab:hover{color:var(--ink)}
.detail-tab.active{color:var(--teal-deep);border-bottom-color:var(--teal)}
.adj-table{width:100%;border-collapse:collapse;margin:.4rem 0 .95rem;font-size:.83rem}
.adj-table th{padding:.45rem .35rem;background:transparent;font-size:.68rem}
.adj-table td{padding:.52rem .35rem;border-bottom:1px solid #edf1f2}
.cite-box{
  padding:.75rem .9rem;border-radius:10px;background:var(--teal-soft);
  border-left:3px solid var(--teal);font-size:.82rem;margin:.4rem 0 .95rem
}
.notice-toggle{display:flex;gap:.35rem;margin:.45rem 0 .5rem}
.notice-box{
  padding:.75rem .9rem;border-radius:10px;border:1px solid var(--line);
  background:#fbfdfd;font-size:.83rem;line-height:1.5
}
.detail-footer{display:flex;justify-content:flex-end;gap:.55rem;margin-top:1rem;padding-top:.85rem;border-top:1px solid var(--line)}
tr.row-selected{background:var(--teal-soft) !important}
tr.row-selectable{cursor:pointer}
.btn-new{padding:.5rem .9rem;font-size:.84rem}
@media(max-width:1100px){
  .split-layout{grid-template-columns:1fr}
  .detail-panel{position:static}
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
  <style>{_workbench_css()}
/* --- Split-Screen Sign-In Overlay (Section 10) --- */
#login-panel.login-split {{
  position: fixed;
  inset: 0;
  z-index: 900;
  display: grid;
  grid-template-columns: 1.15fr 1fr;
  padding: 0;
  margin: 0;
  border: 0;
  border-radius: 0;
  box-shadow: none;
  background: #f4f7f9;
  overflow: hidden;
}}
#login-panel.login-split.hidden {{ display: none; }}
.login-brand {{
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 2.5rem 3.25rem;
  color: #fff;
  background:
    radial-gradient(circle at 75% 15%, rgba(90, 209, 224, 0.35), transparent 42%),
    radial-gradient(circle at 20% 85%, rgba(42, 181, 200, 0.25), transparent 45%),
    linear-gradient(155deg, #007c92 0%, #0d6b80 55%, #074756 100%);
  overflow: hidden;
}}
.login-brand::before {{
  content: "";
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(rgba(255,255,255,0.06) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255,255,255,0.06) 1px, transparent 1px);
  background-size: 36px 36px;
  pointer-events: none;
}}
.login-brand-logo {{
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: .65rem;
  font-weight: 700;
  font-size: 1.05rem;
  letter-spacing: -.01em;
}}
.login-brand-mark {{
  width: 30px;
  height: 30px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  background: rgba(255,255,255,0.18);
  border: 1px solid rgba(255,255,255,0.28);
  font-size: 1rem;
}}
.login-hero {{
  position: relative;
  z-index: 1;
  max-width: 520px;
}}
.login-hero h1 {{
  margin: 0 0 .9rem;
  font-size: clamp(2rem, 3.2vw, 2.85rem);
  line-height: 1.1;
  letter-spacing: -.03em;
  color: #fff;
}}
.login-hero h1 .accent {{ color: #5ad1e0; }}
.login-hero p {{
  margin: 0 0 1.75rem;
  color: rgba(255,255,255,0.88);
  font-size: .98rem;
  line-height: 1.55;
}}
.login-tiles {{
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: .85rem;
}}
.login-tile {{
  padding: .9rem 1rem;
  border-radius: 10px;
  background: rgba(255,255,255,0.1);
  border: 1px solid rgba(255,255,255,0.18);
  backdrop-filter: blur(6px);
}}
.login-tile strong {{
  display: block;
  font-size: .85rem;
  margin-bottom: .25rem;
  color: #fff;
}}
.login-tile span {{
  display: block;
  font-size: .76rem;
  line-height: 1.35;
  color: rgba(255,255,255,0.82);
}}
.login-brand-foot {{
  position: relative;
  z-index: 1;
  font-size: .75rem;
  color: rgba(255,255,255,0.72);
}}
.login-card-wrap {{
  display: grid;
  place-items: center;
  padding: 2rem;
  background: #f4f7f9;
}}
.login-card {{
  width: 100%;
  max-width: 390px;
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 14px;
  padding: 2.25rem 2rem 1.75rem;
  box-shadow: 0 12px 32px rgba(15, 23, 42, 0.06);
}}
.login-card h2 {{
  margin: 0 0 .35rem;
  font-size: 1.45rem;
  color: #0f172a;
}}
.login-card .login-sub {{
  margin: 0 0 1.4rem;
  color: #64748b;
  font-size: .88rem;
}}
.login-card .auth-grid {{
  display: grid;
  grid-template-columns: 1fr;
  gap: .95rem;
}}
.login-card .auth-grid input {{
  width: 100%;
  box-sizing: border-box;
  padding: .7rem .85rem;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  background: #f8fafc;
  font-size: .92rem;
}}
.login-card .auth-grid input:focus {{
  outline: none;
  border-color: #0d6b80;
  background: #fff;
  box-shadow: 0 0 0 3px rgba(13, 107, 128, 0.14);
}}
.login-card .btn {{
  width: 100%;
  padding: .75rem 1rem;
  border-radius: 8px;
  background: #0d6b80;
  color: #fff;
  font-weight: 600;
  font-size: .95rem;
  border: 0;
  cursor: pointer;
}}
.login-card .btn:hover {{ background: #007c92; }}
.login-card-foot {{
  margin-top: 1.25rem;
  padding-top: .9rem;
  border-top: 1px solid #f1f5f9;
  display: flex;
  justify-content: space-between;
  font-size: .72rem;
  color: #64748b;
}}
.login-dot {{
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #10b981;
  margin-right: .35rem;
}}
@media (max-width: 900px) {{
  #login-panel.login-split {{ grid-template-columns: 1fr; }}
  .login-brand {{ display: none; }}
}}
/* --- Post-Login Workbench Redesign (Section 11) --- */
body {{
  background: #f1f5f7;
}}
.shell.shell-wide {{
  max-width: none;
  width: 100%;
  margin: 0;
  padding: 1.25rem 1.5rem 2rem 244px;
  min-height: 100vh;
  box-sizing: border-box;
}}
#workbench-split, .split-layout {{
  width: 100%;
  max-width: none;
  grid-template-columns: minmax(0, 1.35fr) minmax(380px, 0.95fr);
  gap: 1.15rem;
}}
.overview, .topbar, .banner {{
  width: 100%;
  max-width: none;
  box-sizing: border-box;
}}
.app-sidebar {{
  position: fixed;
  inset: 0 auto 0 0;
  width: 224px;
  background: linear-gradient(180deg, #063d4a 0%, #095264 55%, #0d6b80 100%);
  color: #e2f1f4;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 1.25rem 0.9rem;
  z-index: 40;
  box-shadow: 2px 0 12px rgba(6, 61, 74, 0.14);
}}
.sb-brand {{
  display: flex;
  align-items: center;
  gap: 0.6rem;
  padding: 0.25rem 0.5rem 1.25rem;
  border-bottom: 1px solid rgba(255,255,255,0.1);
  margin-bottom: 1rem;
}}
.sb-mark {{
  width: 28px;
  height: 28px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  background: rgba(90, 209, 224, 0.2);
  color: #5ad1e0;
  font-size: 0.95rem;
  font-weight: 700;
}}
.sb-title {{
  font-size: 0.92rem;
  font-weight: 700;
  color: #fff;
  line-height: 1.15;
}}
.sb-sub {{
  font-size: 0.68rem;
  color: rgba(226, 241, 244, 0.72);
}}
.sb-group-label {{
  font-size: 0.64rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: rgba(226, 241, 244, 0.5);
  padding: 0.7rem 0.6rem 0.35rem;
}}
.sb-nav {{
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
}}
.sb-link {{
  display: flex;
  align-items: center;
  gap: 0.55rem;
  padding: 0.55rem 0.65rem;
  border-radius: 8px;
  color: rgba(226, 241, 244, 0.85);
  text-decoration: none;
  font-size: 0.84rem;
  font-weight: 500;
  border: 0;
  background: transparent;
  width: 100%;
  text-align: left;
  cursor: pointer;
}}
.sb-link:hover {{
  background: rgba(255,255,255,0.09);
  color: #fff;
}}
.sb-link.active {{
  background: rgba(90, 209, 224, 0.18);
  color: #fff;
  font-weight: 600;
}}
.sb-foot {{
  padding: 0.8rem 0.5rem 0.2rem;
  border-top: 1px solid rgba(255,255,255,0.1);
  display: flex;
  align-items: center;
  gap: 0.55rem;
}}
.sb-avatar {{
  width: 30px;
  height: 30px;
  border-radius: 50%;
  background: rgba(90, 209, 224, 0.25);
  color: #fff;
  font-size: 0.72rem;
  font-weight: 700;
  display: grid;
  place-items: center;
  flex: none;
}}
.sb-user {{
  min-width: 0;
  flex: 1;
}}
.sb-user strong {{
  display: block;
  font-size: 0.8rem;
  color: #fff;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.sb-user span {{
  font-size: 0.68rem;
  color: rgba(226, 241, 244, 0.7);
}}
.topbar {{
  background: transparent;
  border: 0;
  box-shadow: none;
  padding: 0 0 1rem;
  margin-bottom: 0;
}}
.overview {{
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 0.9rem;
  margin-bottom: 1.15rem;
}}
.metric-card {{
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 11px;
  padding: 1rem 1.1rem;
  text-align: left;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}}
.metric-card.active {{
  border-color: #0d6b80;
  box-shadow: 0 0 0 2px rgba(13, 107, 128, 0.14);
}}
.metric-value {{
  font-size: 1.65rem;
  color: #0f172a;
  font-variant-numeric: tabular-nums;
}}
.insights-row {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0.9rem;
  margin-bottom: 1.15rem;
}}
.insight-card {{
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 12px;
  padding: 1rem 1.15rem;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
}}
.insight-title {{
  font-size: 0.72rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: #64748b;
  margin: 0 0 0.55rem;
}}
.insight-big {{
  font-size: 1.55rem;
  font-weight: 700;
  color: #0f172a;
  font-variant-numeric: tabular-nums;
  margin-bottom: 0.55rem;
}}
.bar-row {{
  display: grid;
  grid-template-columns: 88px 1fr auto;
  align-items: center;
  gap: 0.6rem;
  font-size: 0.78rem;
  margin-bottom: 0.38rem;
}}
.bar-track {{
  height: 7px;
  background: #e2e8f0;
  border-radius: 999px;
  overflow: hidden;
}}
.bar-fill {{
  height: 100%;
  border-radius: 999px;
  background: #0d6b80;
}}
.bar-fill.risk {{ background: #dc2626; }}
.bar-fill.muted {{ background: #64748b; }}
.bar-val {{
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  color: #0f172a;
}}
.core-kv {{
  display: flex;
  justify-content: space-between;
  font-size: 0.8rem;
  padding: 0.25rem 0;
  border-bottom: 1px solid #f1f5f9;
}}
.core-kv:last-child {{ border-bottom: 0; }}
.core-kv span:last-child {{
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}}
.pill-core-ok {{
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  background: #dcfce7;
  color: #15803d;
  font-size: 0.74rem;
  font-weight: 600;
  padding: 0.15rem 0.55rem;
  border-radius: 999px;
  margin-bottom: 0.45rem;
}}
.tabular {{ font-variant-numeric: tabular-nums; }}
@media (max-width: 1100px) {{
  .insights-row {{ grid-template-columns: 1fr; }}
}}
#queue-panel.panel, .detail-panel.panel {{
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 12px;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
}}
.btn-new, .btn:not(.secondary):not(.link-btn) {{
  background: #0d6b80;
  color: #fff;
  border-color: #0d6b80;
}}
.btn-new:hover, .btn:not(.secondary):not(.link-btn):hover {{
  background: #007c92;
}}
@media (max-width: 820px) {{
  .app-sidebar {{
    position: static;
    width: auto;
    flex-direction: row;
    align-items: center;
    padding: 0.65rem 1rem;
  }}
  .sb-group-label, .sb-foot {{ display: none; }}
  .sb-brand {{ border: 0; margin: 0; padding: 0; }}
  .sb-nav {{ flex-direction: row; }}
  .shell.shell-wide {{ padding: 1rem; }}
  .overview {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
}}
</style>
</head>
<body>
  <aside class="app-sidebar hidden" id="app-sidebar" aria-label="Primary navigation">
    <div>
      <div class="sb-brand">
        <span class="sb-mark" aria-hidden="true">✦</span>
        <div>
          <div class="sb-title">Starr ClaimLens</div>
          <div class="sb-sub">Officer workbench</div>
        </div>
      </div>
      <div class="sb-group-label">Work</div>
      <nav class="sb-nav">
        <button type="button" class="sb-link active" onclick="window.scrollTo({{top:0,behavior:'smooth'}})">Claims queue</button>
        <button type="button" class="sb-link" onclick="document.querySelector('[data-bucket=needs_review]')?.click()">Needs review</button>
        <a class="sb-link" href="/workbench/core/status" target="_blank" rel="noopener">Core system</a>
      </nav>
      <div class="sb-group-label">System</div>
      <nav class="sb-nav">
        <a class="sb-link" href="/docs">API docs</a>
        <a class="sb-link" href="/healthz">Health</a>
      </nav>
    </div>
    <div class="sb-foot">
      <div class="sb-avatar" aria-hidden="true">AD</div>
      <div class="sb-user">
        <strong>Officer</strong>
        <span>Local session</span>
      </div>
    </div>
  </aside>
  <main class="shell shell-wide">
    <div class="topbar">
      <div>
        <p class="brand-mark">Starr<span>Health Claims Copilot</span></p>
        <p class="lede">Local officer workbench for recommendation review · Recommendation only</p>
      </div>
      <nav class="nav-links" aria-label="Workbench links">
        <a href="/docs">API docs</a>
        <a href="/healthz">Health</a>
        <button type="button" class="link-btn hidden" id="logout-btn">Sign out</button>
        <button type="button" class="btn btn-new hidden" id="new-claim-btn">+ New Claim Settlement</button>
      </nav>
    </div>

    <aside class="banner" role="note">
      <div>
        <strong>Recommendation only</strong>
        Extracted fields are evidence leads. Mock core submissions stay simulated on this machine.
      </div>
    </aside>

    <section class="overview hidden" id="queue-overview" aria-label="Queue overview">
      <button type="button" class="metric-card active" data-bucket="">
        <div class="metric-head"><span class="metric-label">Total claims</span><span class="metric-dot all"></span></div>
        <strong class="metric-value" id="metric-total">—</strong>
        <span class="metric-sub">All local claims</span>
      </button>
      <button type="button" class="metric-card" data-bucket="pending">
        <div class="metric-head"><span class="metric-label">Pending</span><span class="metric-dot pending"></span></div>
        <strong class="metric-value" id="metric-pending">—</strong>
        <span class="metric-sub">Queued or processing</span>
      </button>
      <button type="button" class="metric-card" data-bucket="stuck">
        <div class="metric-head"><span class="metric-label">Stuck / Failed</span><span class="metric-dot stuck"></span></div>
        <strong class="metric-value" id="metric-stuck">—</strong>
        <span class="metric-sub">Failed or stalled &ge;15m</span>
      </button>
      <button type="button" class="metric-card" data-bucket="needs_review">
        <div class="metric-head"><span class="metric-label">Needs review</span><span class="metric-dot review"></span></div>
        <strong class="metric-value" id="metric-review">—</strong>
        <span class="metric-sub">Flags or low confidence</span>
      </button>
      <button type="button" class="metric-card" data-bucket="ready">
        <div class="metric-head"><span class="metric-label">Ready / Decided</span><span class="metric-dot ready"></span></div>
        <strong class="metric-value" id="metric-ready">—</strong>
        <span class="metric-sub">Clean or completed</span>
      </button>
    </section>

    <section class="insights-row" id="insights-row" aria-label="Queue insights">
      <div class="insight-card">
        <p class="insight-title">Claim exposure</p>
        <div class="insight-big" id="ins-payable-total">₹0.00 L</div>
        <div class="bar-row"><span>Claimed</span><div class="bar-track"><div class="bar-fill muted" id="ins-bar-billed" style="width:100%"></div></div><span class="bar-val" id="ins-billed-val">₹0.00 L</span></div>
        <div class="bar-row"><span>Payable</span><div class="bar-track"><div class="bar-fill" id="ins-bar-payable" style="width:0%"></div></div><span class="bar-val" id="ins-payable-val">₹0.00 L</span></div>
      </div>
      <div class="insight-card">
        <p class="insight-title">Exception flags</p>
        <div id="ins-flags-list"><p class="muted" style="font-size:.82rem;margin:0">Loading risk signals…</p></div>
      </div>
      <div class="insight-card">
        <p class="insight-title">Core system / SOAP</p>
        <div class="pill-core-ok" id="ins-core-badge">Connected (local)</div>
        <div class="core-kv"><span>Policies synced</span><span id="ins-core-policies">0</span></div>
        <div class="core-kv"><span>Accepted / delivered</span><span id="ins-core-accepted">0</span></div>
        <div class="core-kv"><span>Pending / waiting</span><span id="ins-core-pending">0</span></div>
        <div class="core-kv"><span>Failed / discrepancies</span><span id="ins-core-failed">0</span></div>
      </div>
    </section>

    <section class="panel login-split hidden" id="login-panel" aria-labelledby="login-title">
      <div class="login-brand">
        <div class="login-brand-logo">
          <span class="login-brand-mark" aria-hidden="true">✦</span>
          <span>Starr ClaimLens</span>
        </div>
        <div class="login-hero">
          <h1>Claims settled with <span class="accent">evidence,</span> not guesswork.</h1>
          <p>Every payable amount traces back to a line on the bill and a clause in the policy, and the officer makes the final call.</p>
          <div class="login-tiles">
            <div class="login-tile"><strong>On-server OCR</strong><span>Scans and phone photos are read on this machine.</span></div>
            <div class="login-tile"><strong>Cited decisions</strong><span>Every deduction quotes its policy clause.</span></div>
            <div class="login-tile"><strong>Fraud signals</strong><span>Duplicate bills, mismatched names and impossible dates are flagged.</span></div>
            <div class="login-tile"><strong>Full audit trail</strong><span>Every action and core-system handoff is recorded.</span></div>
          </div>
        </div>
        <div class="login-brand-foot">Officer-assist tool · recommendations require human approval</div>
      </div>
      <div class="login-card-wrap">
        <div class="login-card">
          <h2 id="login-title">Welcome back</h2>
          <p class="login-sub">Sign in to open your claims queue.</p>
          <form class="auth-grid" id="login-form">
            <label>Username<input name="username" autocomplete="username" placeholder="Username" required></label>
            <label>Password<input name="password" type="password" autocomplete="current-password" placeholder="Password" required></label>
            <button class="btn" type="submit">Sign in</button>
            <p class="error" id="login-error" aria-live="polite"></p>
          </form>
          <div class="login-card-foot">
            <span><span class="login-dot"></span>Secure session · CSRF protected</span>
            <span>Local workstation</span>
          </div>
        </div>
      </div>
    </section>

    <div class="split-layout hidden" id="workbench-split">
      <section class="panel" id="queue-panel" aria-labelledby="queue-title">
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
              <tr><th>Claim &amp; Patient</th><th>Treatment</th><th>Recommendation</th><th>Signals</th><th>Status</th><th>Action</th></tr>
            </thead>
            <tbody id="rows"></tbody>
          </table>
        </div>
      </section>

      <aside class="panel detail-panel" id="detail-panel" aria-label="Claim review panel">
        <div id="detail-placeholder" class="empty">Select a claim from the queue to review its summary, adjudication breakdown, source documents, and policy citations.</div>
        <div id="detail-content" class="hidden">
          <div class="detail-head">
            <div>
              <h2 class="detail-title" id="d-title">Claim Review</h2>
              <div class="detail-sub" id="d-sub">Policy: —</div>
            </div>
            <span class="status" id="d-badge">—</span>
          </div>
          <div class="detail-tabs" role="tablist">
            <button type="button" class="detail-tab active" data-tab="summary">Summary &amp; Adjudication</button>
            <button type="button" class="detail-tab" data-tab="docs">Source Docs</button>
            <button type="button" class="detail-tab" data-tab="policy">Policy Review</button>
          </div>
          <div id="tab-summary">
            <div id="d-flag-banner" class="banner hidden" style="margin:0 0 .85rem"></div>
            <strong style="font-size:.82rem">Claim Calculation Summary</strong>
            <table class="adj-table">
              <thead><tr><th>Field</th><th>Extracted</th><th>Calculated</th><th>Final Audit</th></tr></thead>
              <tbody id="d-adj-body"></tbody>
            </table>
            <strong style="font-size:.82rem">Evaluation Rationale (rule-based, not LLM-generated)</strong>
            <div class="notice-box" id="d-rationale-box" style="margin:.4rem 0 .95rem">—</div>
            <strong style="font-size:.82rem">Policy Citation <span class="muted">(Hybrid Retrieval)</span></strong>
            <div class="cite-box" id="d-cite-box">—</div>
            <strong style="font-size:.82rem">Bilingual Notice Preview</strong>
            <div class="muted" style="font-size:.75rem;margin:.2rem 0">Rule-based template; this preview is not LLM-generated.</div>
            <div class="notice-toggle">
              <button type="button" class="tab-pill active" id="notice-btn-en">English</button>
              <button type="button" class="tab-pill" id="notice-btn-hi">हिंदी</button>
            </div>
            <ul class="notice-box" id="d-notice-box" style="margin:0;padding:.75rem .9rem .75rem 1.6rem">—</ul>
          </div>
          <div id="tab-docs" class="hidden">
            <div id="d-docs-list" class="muted" style="font-size:.85rem">No source documents attached.</div>
            <form id="add-docs-form" style="margin-top:1rem;padding-top:.85rem;border-top:1px solid var(--line);display:grid;gap:.55rem">
              <label style="font-size:.8rem">Add additional evidence / documents (PDF, JPG, PNG)
                <input id="add-docs-input" type="file" accept=".pdf,.jpg,.jpeg,.png" multiple required>
              </label>
              <div style="display:flex;align-items:center;gap:.6rem">
                <button type="submit" class="btn secondary" id="add-docs-btn" style="padding:.45rem .8rem;font-size:.82rem">Upload &amp; Re-evaluate</button>
                <span class="muted" id="add-docs-msg" style="font-size:.78rem"></span>
              </div>
            </form>
          </div>
          <div id="tab-policy" class="hidden">
            <div id="d-policy-info" class="muted" style="font-size:.85rem;margin-bottom:.9rem">No policy review details available.</div>
            <form id="change-policy-form" style="display:grid;gap:.55rem;padding-top:.75rem;border-top:1px solid var(--line)">
              <label style="font-size:.8rem">Change assigned policy
                <select id="change-policy-select" required></select>
              </label>
              <div style="display:flex;align-items:center;gap:.6rem">
                <button type="submit" class="btn secondary" id="change-policy-btn" style="padding:.45rem .8rem;font-size:.82rem">Apply Policy &amp; Re-evaluate</button>
                <span class="muted" id="change-policy-msg" style="font-size:.78rem"></span>
              </div>
            </form>
            <form id="upload-policy-form" style="display:grid;gap:.55rem;margin-top:.9rem;padding-top:.75rem;border-top:1px solid var(--line)">
              <label style="font-size:.8rem">Upload new policy PDF
                <input id="upload-policy-file" type="file" accept=".pdf" required>
              </label>
              <div style="display:flex;align-items:center;gap:.6rem">
                <button type="submit" class="btn secondary" id="upload-policy-btn" style="padding:.45rem .8rem;font-size:.82rem">Upload Policy PDF</button>
                <span class="muted" id="upload-policy-msg" style="font-size:.78rem"></span>
              </div>
            </form>
          </div>
          <div class="detail-footer">
            <button type="button" class="btn secondary" id="d-reeval-btn">Re-evaluate</button>
            <a class="btn secondary" id="d-open-full" href="/">Open full view</a>
            <a class="btn" id="d-confirm-link" href="/">Review &amp; Decide</a>
          </div>
        </div>
      </aside>
    </div>
    <div id="upload-modal" class="hidden" style="position:fixed;inset:0;z-index:50;background:rgba(21,32,43,.45);display:grid;place-items:center;padding:1rem">
      <div class="panel" style="width:min(520px,100%);padding:1.4rem 1.5rem">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:.75rem">
          <h2 style="margin:0">New Claim Settlement</h2>
          <button type="button" class="link-btn" id="upload-close-btn">Close</button>
        </div>
        <p class="muted" style="font-size:.84rem;margin:0 0 1rem">Upload claim PDFs/images and select the policy document to run extraction and adjudication.</p>
        <form id="upload-form" style="display:grid;gap:.85rem">
          <label>Claim ID
            <input name="claim_id" id="upload-claim-id" placeholder="e.g. CLM-2026-001" required>
          </label>
          <label>Policy Document
            <select name="policy_number" id="upload-policy" required>
              <option value="">Loading policies…</option>
            </select>
          </label>
          <label>Claim Files (PDF, JPG, PNG)
            <input name="files" id="upload-files" type="file" accept=".pdf,.jpg,.jpeg,.png" multiple required>
          </label>
          <p class="error" id="upload-error" aria-live="polite" style="margin:0"></p>
          <div style="display:flex;justify-content:flex-end;gap:.55rem;margin-top:.25rem">
            <button type="button" class="btn secondary" id="upload-cancel-btn">Cancel</button>
            <button type="submit" class="btn" id="upload-submit-btn">Upload &amp; Process</button>
          </div>
        </form>
      </div>
    </div>
  </main>
  <script>
  const csrfKey = 'starr_csrf';
  const loginPanel = document.getElementById('login-panel');
  const appSidebar = document.getElementById('app-sidebar');
  const queuePanel = document.getElementById('workbench-split');
  const queueOverview = document.getElementById('queue-overview');
  const detailPlaceholder = document.getElementById('detail-placeholder');
  const detailContent = document.getElementById('detail-content');
  let selectedClaimId = '';
  let currentNotice = {{ en: [], hi: [] }};
  let noticeLang = 'en';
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
  let activeBucket = '';

  function statusClass(status) {{
    return 'status ' + String(status || '').replace(/\\s+/g, '_');
  }}

  function confBand(value) {{
    if (value == null) return '';
    if (value >= 0.65) return 'good';
    if (value >= 0.4) return 'review';
    return 'low';
  }}

  function formatOpened(value) {{
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleString(undefined, {{ dateStyle: 'medium', timeStyle: 'short' }});
  }}

  function matchesBucket(claim) {{
    if (!activeBucket) return true;
    if (activeBucket === 'ready') return ['ready', 'decided'].includes(claim.bucket);
    return claim.bucket === activeBucket;
  }}

  function renderQueue() {{
    const search = searchInput.value.trim().toLocaleLowerCase();
    const selectedStatus = statusFilter.value;
    const filtered = queueData.filter((claim) => {{
      const matchesSearch = !search ||
        String(claim.claim_id || '').toLocaleLowerCase().includes(search) ||
        String(claim.policy_number || '').toLocaleLowerCase().includes(search) ||
        String(claim.patient_name || '').toLocaleLowerCase().includes(search) ||
        String(claim.diagnosis || '').toLocaleLowerCase().includes(search) ||
        String(claim.error_code || '').toLocaleLowerCase().includes(search);
      const matchesStatus = !selectedStatus || claim.status === selectedStatus;
      return matchesSearch && matchesStatus && matchesBucket(claim);
    }});
    queueCount.textContent = filtered.length + ' of ' + queueData.length + ' claims';
    queueTable.classList.toggle('hidden', filtered.length === 0);
    queueEmpty.classList.toggle('hidden', filtered.length !== 0 || queueData.length === 0);
    if (filtered.length === 0 && queueData.length > 0) {{
      queueEmpty.textContent = 'No claims match these filters. Try a different search or bucket.';
      queueEmpty.classList.remove('hidden');
    }} else {{
      queueEmpty.textContent = 'No claims in the local queue yet.';
    }}
    rows.replaceChildren(...filtered.map((claim) => {{
      const tr = document.createElement('tr');
      tr.className = 'row-selectable' + (claim.claim_id === selectedClaimId ? ' row-selected' : '');
      tr.addEventListener('click', (e) => {{
        if (e.target.tagName !== 'A') selectClaim(claim.claim_id);
      }});
      const confTd = document.createElement('td');
      if (typeof claim.avg_confidence === 'number') {{
        const pct = Math.round(claim.avg_confidence * 100);
        const wrap = document.createElement('div');
        wrap.className = 'conf-wrap';
        const bar = document.createElement('div');
        bar.className = 'conf-bar';
        const fill = document.createElement('span');
        fill.className = 'conf-fill ' + confBand(claim.avg_confidence);
        fill.style.width = Math.max(0, Math.min(100, pct)) + '%';
        bar.appendChild(fill);
        const num = document.createElement('span');
        num.className = 'conf-num';
        num.textContent = pct + '%';
        wrap.append(bar, num);
        confTd.appendChild(wrap);
      }} else {{
        confTd.className = 'muted';
        confTd.textContent = 'Unscored';
      }}

      const detailsTd = document.createElement('td');
      const notes = [];
      let noteClass = 'detail-note';
      if (claim.error_code) {{
        notes.push(claim.error_code);
        noteClass = 'detail-note danger';
      }} else if (claim.is_stuck) {{
        notes.push('Stuck ' + (claim.age_minutes || 0) + 'm');
        noteClass = 'detail-note danger';
      }}
      if (claim.flag_count > 0) {{
        notes.push(claim.flag_count + ' flag' + (claim.flag_count === 1 ? '' : 's'));
        if (noteClass === 'detail-note') noteClass = 'detail-note warn';
      }}
      if (claim.low_quality_pages > 0) {{
        notes.push(claim.low_quality_pages + ' low-quality pg');
        if (noteClass === 'detail-note') noteClass = 'detail-note warn';
      }}
      if (!notes.length && claim.decision) {{
        notes.push('Rec: ' + claim.decision);
      }}
      const detailSpan = document.createElement('div');
      detailSpan.className = noteClass;
      detailSpan.textContent = notes.length ? notes.join(' · ') : '—';
      detailsTd.appendChild(detailSpan);

      const fmtInr = (v) => {{
        if (v === null || v === undefined || v === '') return '—';
        const n = Number(v);
        return Number.isFinite(n) ? '₹' + n.toLocaleString('en-IN', {{ maximumFractionDigits: 2 }}) : String(v);
      }};
      const ageAgo = (m) => {{
        const mins = Number(m || 0);
        if (mins < 60) return 'updated ' + mins + 'm ago';
        const hrs = Math.floor(mins / 60);
        if (hrs < 24) return 'updated ' + hrs + 'h ago';
        return 'updated ' + Math.floor(hrs / 24) + 'd ago';
      }};

      const cpTd = document.createElement('td');
      const idEl = document.createElement('div');
      idEl.className = 'claim-id';
      idEl.textContent = claim.claim_id;
      const pEl = document.createElement('div');
      pEl.style.fontSize = '.8rem';
      pEl.style.color = '#334155';
      const ageTxt = claim.member_age ? ', ' + claim.member_age + 'y' : '';
      pEl.textContent = (claim.patient_name || 'Patient pending') + ageTxt + ' · ' + (claim.policy_number || '');
      const subEl = document.createElement('div');
      subEl.className = 'muted';
      subEl.style.fontSize = '.72rem';
      subEl.textContent = (claim.plan_name ? claim.plan_name + ' · ' : '') + ageAgo(claim.age_minutes);
      cpTd.append(idEl, pEl, subEl);

      const trTd = document.createElement('td');
      const dxEl = document.createElement('div');
      dxEl.style.fontWeight = '600';
      dxEl.style.fontSize = '.84rem';
      dxEl.textContent = claim.diagnosis || '—';
      const hospEl = document.createElement('div');
      hospEl.className = 'muted';
      hospEl.style.fontSize = '.74rem';
      hospEl.textContent = claim.hospital || '';
      trTd.append(dxEl, hospEl);

      const recTd = document.createElement('td');
      const decPill = document.createElement('span');
      const dec = String(claim.decision || 'query').toLowerCase();
      decPill.style.display = 'inline-block';
      decPill.style.padding = '.12rem .5rem';
      decPill.style.borderRadius = '999px';
      decPill.style.fontSize = '.7rem';
      decPill.style.fontWeight = '700';
      decPill.style.marginBottom = '.2rem';
      if (dec === 'query') {{ decPill.style.background = '#fef3c7'; decPill.style.color = '#b45309'; }}
      else if (dec === 'partial') {{ decPill.style.background = '#e0f2fe'; decPill.style.color = '#0369a1'; }}
      else if (dec === 'approve') {{ decPill.style.background = '#dcfce7'; decPill.style.color = '#15803d'; }}
      else {{ decPill.style.background = '#fee2e2'; decPill.style.color = '#b91c1c'; }}
      decPill.textContent = dec.charAt(0).toUpperCase() + dec.slice(1);
      const payEl = document.createElement('div');
      payEl.className = 'tabular';
      payEl.style.fontWeight = '700';
      payEl.style.fontSize = '.84rem';
      payEl.textContent = fmtInr(claim.payable_amount);
      const billEl = document.createElement('div');
      billEl.className = 'muted tabular';
      billEl.style.fontSize = '.71rem';
      billEl.textContent = claim.total_billed ? 'of ' + fmtInr(claim.total_billed) + ' billed' : '';
      recTd.append(decPill, payEl, billEl);

      const sigTd = document.createElement('td');
      const ftypes = Array.isArray(claim.flag_types) ? claim.flag_types : [];
      if (ftypes.length) {{
        ftypes.forEach((ft) => {{
          const s = document.createElement('span');
          s.style.display = 'inline-block';
          s.style.background = '#fee2e2';
          s.style.color = '#b91c1c';
          s.style.padding = '.14rem .45rem';
          s.style.borderRadius = '999px';
          s.style.fontSize = '.7rem';
          s.style.fontWeight = '600';
          s.style.marginRight = '.25rem';
          s.textContent = ft.replaceAll('_', ' ');
          sigTd.appendChild(s);
        }});
      }} else if (claim.open_items > 0) {{
        const s = document.createElement('span');
        s.style.color = '#b45309';
        s.style.fontSize = '.75rem';
        s.style.fontWeight = '600';
        s.textContent = claim.open_items + ' open item' + (claim.open_items === 1 ? '' : 's');
        sigTd.appendChild(s);
      }} else {{
        const s = document.createElement('span');
        s.style.color = '#15803d';
        s.style.fontSize = '.75rem';
        s.style.fontWeight = '600';
        s.textContent = '✓ Clean';
        sigTd.appendChild(s);
      }}

      const statusConfTd = document.createElement('td');
      const badge = document.createElement('span');
      const displayBucket = claim.is_stuck ? 'stuck' : claim.status;
      badge.className = statusClass(displayBucket);
      badge.textContent = String(claim.status || '').replaceAll('_', ' ');
      statusConfTd.appendChild(badge);
      if (confTd.firstElementChild) {{
        confTd.firstElementChild.style.marginTop = '.3rem';
        statusConfTd.appendChild(confTd.firstElementChild);
      }}

      const cells = [
        cpTd,
        trTd,
        recTd,
        sigTd,
        statusConfTd,
        (() => {{
          const td = document.createElement('td');
          const link = document.createElement('a');
          link.href = '/workbench/claims/' + encodeURIComponent(claim.claim_id) + '/view';
          link.textContent = 'Open →';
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
    appSidebar.classList.add('hidden');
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
    appSidebar.classList.remove('hidden');
    loginPanel.classList.add('hidden');
    queuePanel.classList.remove('hidden');
    queueOverview.classList.remove('hidden');
    logoutBtn.classList.remove('hidden');
    document.getElementById('new-claim-btn').classList.remove('hidden');
    queueData.splice(0, queueData.length, ...data);
    document.getElementById('metric-total').textContent = data.length;
    document.getElementById('metric-pending').textContent =
      data.filter((claim) => claim.bucket === 'pending').length;
    document.getElementById('metric-stuck').textContent =
      data.filter((claim) => claim.bucket === 'stuck').length;
    document.getElementById('metric-review').textContent =
      data.filter((claim) => claim.bucket === 'needs_review').length;
    document.getElementById('metric-ready').textContent =
      data.filter((claim) => ['ready', 'decided'].includes(claim.bucket)).length;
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

  function fmtMoney(v) {{
    if (v === null || v === undefined || v === '') return '—';
    const n = Number(v);
    return Number.isNaN(n) ? String(v) : 'INR ' + n.toLocaleString('en-IN', {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
  }}

  function humanReason(code) {{
    const map = {{
      'OCR_UNAVAILABLE_OR_NO_TEXT': 'No readable text could be extracted from the uploaded documents',
      'DOCUMENT_TYPE_UNKNOWN:BILL': 'No hospital bill / invoice detected',
      'DOCUMENT_TYPE_UNKNOWN:DISCHARGE': 'No discharge summary detected',
      'INSUFFICIENT_BILL_EVIDENCE': 'Missing itemized bill lines or grand total',
      'TOTAL_MISMATCH': 'Sum of bill lines does not match the stated total',
      'NAME_AGE_MISMATCH': 'Patient name or age differs across documents',
      'DUPLICATE_BILL': 'Duplicate document detected across claims',
      'IMPOSSIBLE_DATES': 'Admission / discharge dates are inconsistent',
      'POLICY_RULE_UNRESOLVED:policy_mapping': 'No structured rules file mapped for this policy',
      'POLICY_RULE_UNRESOLVED:coverage_terms': 'Coverage terms need manual policy verification',
      'UNCITED_CLAUSE:coverage': 'No cited coverage clause attached yet',
    }};
    if (map[code]) return map[code];
    if (String(code).startsWith('QUALITY_LOW_CONFIDENCE:')) {{
      return 'Low confidence on ' + String(code).split(':')[1].replaceAll('_', ' ');
    }}
    return String(code).replaceAll('_', ' ');
  }}

  function renderNotice() {{
    const box = document.getElementById('d-notice-box');
    const items = currentNotice[noticeLang] || [];
    if (!items.length) {{
      box.textContent = '—';
    }} else {{
      box.replaceChildren(...items.map((line) => Object.assign(document.createElement('li'), {{ textContent: line, style: 'margin:.2rem 0' }})));
    }}
    document.getElementById('notice-btn-en').classList.toggle('active', noticeLang === 'en');
    document.getElementById('notice-btn-hi').classList.toggle('active', noticeLang === 'hi');
  }}

  async function selectClaim(claimId) {{
    selectedClaimId = claimId;
    renderQueue();
    const res = await fetch('/workbench/claims/' + encodeURIComponent(claimId), {{ credentials: 'same-origin' }});
    if (!res.ok) return;
    const data = await res.json();
    const result = data.result || {{}};
    const details = data.details || {{}};
    const flags = details.flags || [];
    const fields = details.fields || {{}};
    const steps = details.calculation_steps || [];
    const files = details.files || [];
    const policy = details.policy || {{}};

    detailPlaceholder.classList.add('hidden');
    detailContent.classList.remove('hidden');
    document.getElementById('d-title').textContent = 'Claim Review: ' + data.claim_id;
    document.getElementById('d-sub').textContent = 'Policy: ' + (data.policy_number || '—');
    const badge = document.getElementById('d-badge');
    badge.className = statusClass(data.status);
    badge.textContent = String(data.status || '').replaceAll('_', ' ') + (flags.length ? ' · ' + flags.length + ' flag' + (flags.length === 1 ? '' : 's') : '');

    const flagBanner = document.getElementById('d-flag-banner');
    if (flags.length) {{
      flagBanner.innerHTML = '<div><strong>Flag: ' + String(flags[0].check_id || 'review').replaceAll('_', ' ') + '</strong>' + (flags.length > 1 ? ' (+' + (flags.length - 1) + ' more)' : '') + ' — Officer verification required</div>';
      flagBanner.classList.remove('hidden');
    }} else {{
      flagBanner.classList.add('hidden');
    }}

    const totalBilled = (fields.total_billed && fields.total_billed.value) || (result.fields && result.fields.total_billed);
    const payable = result.payable_amount;
    const adjRows = [
      ['Claimed Total', fmtMoney(totalBilled), fmtMoney(totalBilled), fmtMoney(totalBilled)],
      ['Payable Amount', '—', fmtMoney(payable), fmtMoney(payable)],
      ['Decision', '—', result.decision || '—', result.decision || '—'],
    ];
    const adjBody = document.getElementById('d-adj-body');
    adjBody.replaceChildren(...adjRows.map((cols) => {{
      const tr = document.createElement('tr');
      cols.forEach((c) => {{
        const td = document.createElement('td');
        td.textContent = c;
        tr.appendChild(td);
      }});
      return tr;
    }}));

    const lines = details.lines || [];
    const reasonCodes = details.reason_codes || [];
    const decisionStr = String(result.decision || data.status || 'query').toUpperCase();
    const payableLabel = payable != null ? fmtMoney(payable) : 'Pending review';
    const rationaleBox = document.getElementById('d-rationale-box');
    if (reasonCodes.includes('OCR_UNAVAILABLE_OR_NO_TEXT')) {{
      rationaleBox.textContent = 'This claim is marked ' + decisionStr + ' because no readable text was extracted from the ' + files.length + ' uploaded file(s). Configure OCR/Foundry vision and click Re-evaluate, or upload clearer PDF/image documents.';
    }} else if (lines.length === 0) {{
      rationaleBox.textContent = 'This claim is marked ' + decisionStr + ' because no itemized bill lines were identified across ' + files.length + ' file(s). Review the Source Docs tab or enter/verify values in the full view.';
    }} else if (flags.length > 0) {{
      rationaleBox.textContent = 'This claim is marked ' + decisionStr + ' with ' + flags.length + ' review flag(s) across ' + lines.length + ' extracted bill line(s). Please verify the flagged items before confirming the payable amount (' + payableLabel + ').';
    }} else {{
      rationaleBox.textContent = 'Evaluated ' + lines.length + ' bill line(s) across ' + files.length + ' document(s). Preliminary recommendation is ' + decisionStr + ' with payable amount ' + payableLabel + '.';
    }}

    const citeBox = document.getElementById('d-cite-box');
    const unresolved = policy.unresolved_rules || [];
    if (unresolved.length) {{
      citeBox.innerHTML = '<strong>Policy not yet mapped to structured rules</strong>' +
        '<div style="margin-top:.3rem">Assigned: <strong>' + (policy.policy_number || data.policy_number || '—') + '</strong></div>' +
        '<ul style="margin:.35rem 0 0;padding-left:1.2rem">' +
        unresolved.map((u) => '<li>' + humanReason('POLICY_RULE_UNRESOLVED:' + u) + '</li>').join('') +
        '</ul>' +
        '<div class="muted" style="margin-top:.35rem;font-size:.76rem">Switch or upload a policy PDF in the <strong>Policy Review</strong> tab.</div>';
    }} else {{
      citeBox.textContent = 'Policy ' + (policy.policy_number || data.policy_number || '—') + ' (version: ' + (policy.version || 'v1') + ') — structured rules verified.';
    }}

    const readableReasons = reasonCodes.slice(0, 4).map(humanReason);
    currentNotice = {{
      en: [
        'Claim: ' + data.claim_id + ' (Policy: ' + data.policy_number + ')',
        'Status: ' + decisionStr,
        'Payable Amount: ' + payableLabel,
        'Key Findings: ' + (readableReasons.length ? readableReasons.join('; ') : 'No blocking issues found'),
        'Next Step: ' + (decisionStr === 'APPROVE' ? 'Ready for final officer confirmation.' : 'Officer review required before settlement.'),
      ],
      hi: [
        'दावा: ' + data.claim_id + ' (पॉलिसी: ' + data.policy_number + ')',
        'स्थिति: ' + decisionStr,
        'देय राशि: ' + (payable != null ? '₹' + payable : 'समीक्षा लंबित'),
        'मुख्य कारण: ' + (reasonCodes.length ? reasonCodes.slice(0, 3).map(humanReason).join('; ') : 'कोई गंभीर समस्या नहीं मिली'),
        'अगला कदम: ' + (decisionStr === 'APPROVE' ? 'अंतिम अधिकारी पुष्टि के लिए तैयार।' : 'निपटान से पहले अधिकारी समीक्षा आवश्यक है।'),
      ],
    }};
    renderNotice();

    const docsList = document.getElementById('d-docs-list');
    if (files.length) {{
      docsList.replaceChildren(...files.map((f) => {{
        const div = document.createElement('div');
        div.style.cssText = 'padding:.65rem 0;border-bottom:1px solid var(--line);display:grid;gap:.3rem';
        const topRow = document.createElement('div');
        topRow.style.cssText = 'display:flex;justify-content:space-between;gap:.5rem;align-items:center';
        const info = document.createElement('div');
        info.innerHTML = '<strong>' + f.filename + '</strong><div class="muted" style="font-size:.76rem">' + (f.classification || 'unknown') + ' · ' + (f.page_count || 1) + ' pg</div>';
        const link = document.createElement('a');
        link.href = f.source_url || '#';
        link.target = '_blank';
        link.textContent = 'View';
        topRow.append(info, link);

        const sourcedFields = Object.entries(fields)
          .filter(([k, v]) => v && v.source && v.source.file_id === f.file_id)
          .map(([k, v]) => k.replaceAll('_', ' ') + (v.value != null ? ' (' + v.value + ')' : ''));
        const sourcedLines = lines.filter((l) => l && l.evidence && l.evidence.file_id === f.file_id);
        const rationaleParts = [];
        if (sourcedFields.length) rationaleParts.push('Fields: ' + sourcedFields.join(', '));
        if (sourcedLines.length) rationaleParts.push(sourcedLines.length + ' bill line(s) extracted');
        const rationale = document.createElement('div');
        rationale.className = 'muted';
        rationale.style.cssText = 'font-size:.78rem;line-height:1.4';
        rationale.textContent = rationaleParts.length
          ? 'Sourced: ' + rationaleParts.join(' · ')
          : (f.classification && f.classification !== 'unknown')
            ? 'Sourced: Classified as ' + f.classification + ' (' + (f.page_count || 1) + ' pg) — primary fields/lines were matched from another document in this claim.'
            : 'Sourced: No readable text extracted from this document yet.';

        div.append(topRow, rationale);
        return div;
      }}));
    }} else {{
      docsList.textContent = 'No source documents attached.';
    }}

    const polInfo = document.getElementById('d-policy-info');
    polInfo.textContent = 'Policy: ' + (policy.policy_number || data.policy_number || '—') +
      ' | Version: ' + (policy.version || 'unmapped') +
      ' | Calculation steps: ' + steps.length +
      (unresolved.length ? ' | Unresolved: ' + unresolved.join(', ') : '');

    const fullUrl = '/workbench/claims/' + encodeURIComponent(data.claim_id) + '/view';
    document.getElementById('d-open-full').href = fullUrl;
    document.getElementById('d-confirm-link').href = fullUrl;
  }}

  document.querySelectorAll('.detail-tab').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const tab = btn.dataset.tab;
      document.querySelectorAll('.detail-tab').forEach((b) => b.classList.toggle('active', b === btn));
      document.getElementById('tab-summary').classList.toggle('hidden', tab !== 'summary');
      document.getElementById('tab-docs').classList.toggle('hidden', tab !== 'docs');
      document.getElementById('tab-policy').classList.toggle('hidden', tab !== 'policy');
    }});
  }});
  document.getElementById('notice-btn-en').addEventListener('click', () => {{ noticeLang = 'en'; renderNotice(); }});
  document.getElementById('notice-btn-hi').addEventListener('click', () => {{ noticeLang = 'hi'; renderNotice(); }});

  const reevalBtn = document.getElementById('d-reeval-btn');
  reevalBtn.addEventListener('click', async () => {{
    if (!selectedClaimId) return;
    reevalBtn.disabled = true;
    reevalBtn.textContent = 'Re-evaluating…';
    try {{
      const res = await fetch('/workbench/claims/' + encodeURIComponent(selectedClaimId) + '/reevaluate', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
      }});
      if (res.ok) {{
        await loadQueue();
        await selectClaim(selectedClaimId);
      }}
    }} finally {{
      reevalBtn.disabled = false;
      reevalBtn.textContent = 'Re-evaluate';
    }}
  }});

  document.getElementById('add-docs-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    if (!selectedClaimId) return;
    const msg = document.getElementById('add-docs-msg');
    const btn = document.getElementById('add-docs-btn');
    const input = document.getElementById('add-docs-input');
    if (!input.files.length) return;
    btn.disabled = true;
    msg.textContent = 'Uploading…';
    try {{
      const fd = new FormData();
      for (const file of input.files) fd.append('files', file);
      const res = await fetch('/workbench/claims/' + encodeURIComponent(selectedClaimId) + '/files/upload', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
        body: fd,
      }});
      if (!res.ok) {{
        const detail = await res.json().catch(() => ({{}}));
        msg.textContent = detail.detail || ('Failed (' + res.status + ')');
        return;
      }}
      input.value = '';
      msg.textContent = 'Uploaded & re-evaluated.';
      await loadQueue();
      await selectClaim(selectedClaimId);
    }} finally {{
      btn.disabled = false;
    }}
  }});

  async function populatePolicyDropdowns() {{
    const res = await fetch('/workbench/policies', {{ credentials: 'same-origin' }});
    if (!res.ok) return;
    const list = await res.json();
    const sel = document.getElementById('change-policy-select');
    sel.replaceChildren(...list.map((p) => Object.assign(document.createElement('option'), {{ value: p.id, textContent: p.filename }})));
  }}
  document.querySelector('.detail-tab[data-tab="policy"]').addEventListener('click', populatePolicyDropdowns);

  document.getElementById('change-policy-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    if (!selectedClaimId) return;
    const msg = document.getElementById('change-policy-msg');
    const fd = new FormData();
    fd.append('policy_number', document.getElementById('change-policy-select').value);
    const res = await fetch('/workbench/claims/' + encodeURIComponent(selectedClaimId) + '/policy', {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
      body: fd,
    }});
    if (res.ok) {{
      msg.textContent = 'Policy updated & re-evaluated.';
      await loadQueue();
      await selectClaim(selectedClaimId);
    }} else {{
      const detail = await res.json().catch(() => ({{}}));
      msg.textContent = detail.detail || ('Failed (' + res.status + ')');
    }}
  }});

  document.getElementById('upload-policy-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    const msg = document.getElementById('upload-policy-msg');
    const input = document.getElementById('upload-policy-file');
    if (!input.files.length) return;
    const fd = new FormData();
    fd.append('file', input.files[0]);
    const res = await fetch('/workbench/policies/upload', {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
      body: fd,
    }});
    if (res.ok) {{
      const created = await res.json();
      input.value = '';
      msg.textContent = 'Uploaded ' + created.filename;
      await populatePolicyDropdowns();
    }} else {{
      const detail = await res.json().catch(() => ({{}}));
      msg.textContent = detail.detail || ('Failed (' + res.status + ')');
    }}
  }});

  document.getElementById('refresh-btn').addEventListener('click', () => loadQueue());
  const newClaimBtn = document.getElementById('new-claim-btn');
  const uploadModal = document.getElementById('upload-modal');
  const uploadForm = document.getElementById('upload-form');
  const uploadPolicy = document.getElementById('upload-policy');
  const uploadError = document.getElementById('upload-error');
  const uploadSubmitBtn = document.getElementById('upload-submit-btn');

  async function loadPolicies() {{
    const res = await fetch('/workbench/policies', {{ credentials: 'same-origin' }});
    if (!res.ok) return;
    const list = await res.json();
    uploadPolicy.replaceChildren(
      ...list.map((p) => Object.assign(document.createElement('option'), {{ value: p.id, textContent: p.filename }}))
    );
    if (!list.length) {{
      uploadPolicy.replaceChildren(Object.assign(document.createElement('option'), {{ value: 'operator-supplied', textContent: 'No policy PDFs found' }}));
    }}
  }}

  function closeUploadModal() {{ uploadModal.classList.add('hidden'); uploadError.textContent = ''; }}
  newClaimBtn.addEventListener('click', async () => {{
    uploadError.textContent = '';
    uploadModal.classList.remove('hidden');
    await loadPolicies();
  }});
  document.getElementById('upload-close-btn').addEventListener('click', closeUploadModal);
  document.getElementById('upload-cancel-btn').addEventListener('click', closeUploadModal);

  uploadForm.addEventListener('submit', async (event) => {{
    event.preventDefault();
    uploadError.textContent = '';
    uploadSubmitBtn.disabled = true;
    uploadSubmitBtn.textContent = 'Processing…';
    try {{
      const fd = new FormData();
      fd.append('claim_id', document.getElementById('upload-claim-id').value.trim());
      fd.append('policy_number', uploadPolicy.value);
      for (const file of document.getElementById('upload-files').files) {{
        fd.append('files', file);
      }}
      const res = await fetch('/workbench/claims/upload', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
        body: fd,
      }});
      if (!res.ok) {{
        const detail = await res.json().catch(() => ({{}}));
        uploadError.textContent = detail.detail || ('Upload failed (' + res.status + ')');
        return;
      }}
      const created = await res.json();
      uploadForm.reset();
      closeUploadModal();
      await loadQueue();
      if (created.claim_id) await selectClaim(created.claim_id);
    }} finally {{
      uploadSubmitBtn.disabled = false;
      uploadSubmitBtn.textContent = 'Upload & Process';
    }}
  }});
  searchInput.addEventListener('input', renderQueue);
  statusFilter.addEventListener('change', renderQueue);
  document.querySelectorAll('#queue-overview .metric-card').forEach((card) => {{
    card.addEventListener('click', () => {{
      activeBucket = card.dataset.bucket || '';
      document.querySelectorAll('#queue-overview .metric-card').forEach((el) => {{
        el.classList.toggle('active', el === card);
      }});
      renderQueue();
    }});
  }});
  loadQueue().catch(() => showLogin('Unable to reach the local API.'));
  </script>
</body>
</html>"""


@app.get("/index.html", response_class=HTMLResponse, include_in_schema=False)
def workbench_index() -> str:
    return workbench_home()


def _build_document_diagnostics(
    claim_id: str,
    files: list[dict[str, Any]],
    fields: dict[str, Any],
    lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build per-document extraction diagnostics and quality rationale for Claim Full-View."""
    diagnostics: list[dict[str, Any]] = []
    db = database.connect()
    stored_map: dict[str, dict[str, Any]] = {}
    try:
        for r in db.execute(
            "SELECT file_id, filename, media_type, classification, text_content, page_count FROM stored_files WHERE claim_id = ?",
            (claim_id,),
        ).fetchall():
            stored_map[r["file_id"]] = dict(r)
    finally:
        db.close()

    for f in files:
        fid = str(f.get("file_id") or "")
        stored = stored_map.get(fid, {})
        name = str(f.get("filename") or stored.get("filename") or fid or "document")
        media = str(stored.get("media_type") or "")
        text = str(stored.get("text_content") or "")
        page_count = max(1, int(f.get("page_count") or stored.get("page_count") or 1))
        is_image = media.startswith("image/") or name.lower().endswith((".jpg", ".jpeg", ".png"))

        from copilot.agents import sources as _ocr_src
        parsed_ocr_pages = _ocr_src.ocr_pages(text)
        char_count = sum(len(page.text.strip()) for page in parsed_ocr_pages)
        chars_per_page = char_count / page_count
        stored_pages: list[dict[str, Any]] = []
        if text.strip().startswith("{"):
            try:
                stored_data = json.loads(text)
            except json.JSONDecodeError:
                stored_data = {}
            if isinstance(stored_data, dict) and isinstance(stored_data.get("pages"), list):
                stored_pages = [
                    page for page in stored_data["pages"] if isinstance(page, dict)
                ]
        methods = {
            str(page.get("method") or "").casefold()
            for page in stored_pages
            if page.get("method")
        }
        line_confs = [
            float(ln.confidence)
            for pg in parsed_ocr_pages
            for ln in pg.lines
            if ln.confidence is not None
        ]
        page_confidences: dict[int, float] = {}
        for page_record in stored_pages:
            page_number = int(page_record.get("page") or 1)
            raw_confidence = page_record.get("confidence")
            if isinstance(raw_confidence, (int, float)):
                page_confidences[page_number] = float(raw_confidence)
        for parsed_page in parsed_ocr_pages:
            if parsed_page.page in page_confidences:
                continue
            confidence_values = [
                float(line.confidence)
                for line in parsed_page.lines
                if line.confidence is not None
            ]
            if confidence_values:
                page_confidences[parsed_page.page] = (
                    sum(confidence_values) / len(confidence_values)
                )
        score = (
            round(sum(page_confidences.values()) / len(page_confidences), 2)
            if page_confidences
            else None
        )

        if any("embedded_text" in method or "pdfium-text" in method for method in methods):
            extractor_used = "PDFium (embedded text)"
            routing_reason = "Digital text extracted locally with PDFium; no confidence score is emitted for embedded text."
        elif any("rapidocr" in method for method in methods) or line_confs:
            extractor_used = "RapidOCR (local OCR)"
            routing_reason = (
                f"Read locally with RapidOCR ({len(line_confs)} measured line confidence value(s))."
                if line_confs
                else "Read locally with RapidOCR; no confidence values were recorded."
            )
        elif any("gpt-4.1-mini-vision" in method for method in methods):
            extractor_used = "gpt-4.1-mini Vision"
            routing_reason = "Flagged page(s) were extracted with gpt-4.1-mini Vision; the model did not return confidence scores."
        elif any("tier2_unavailable" in method for method in methods):
            extractor_used = "Tier 2 unavailable"
            routing_reason = "The page required OCR or vision extraction, but no Tier 2 result was recorded."
        elif not is_image and chars_per_page >= 80:
            extractor_used = "Embedded PDF text (likely; legacy record)"
            routing_reason = "This older record has no stored extractor metadata; text density suggests embedded PDF text."
        else:
            extractor_used = "Extractor not recorded"
            routing_reason = "This older record does not retain the extraction method; re-evaluate to record it."
        doc_type = (
            "Scanned Image" if is_image else
            "Digital PDF" if "PDFium" in extractor_used or "Embedded PDF text" in extractor_used else
            "Scanned PDF" if "rapidocr" in " ".join(methods) else
            "Document"
        )

        breakdown: list[dict[str, str]] = []
        if score is not None:
            breakdown.append({
                "factor": "Measured extraction confidence",
                "delta": f"{score:.2f}",
            })
        else:
            breakdown.append({
                "factor": "Confidence not emitted by the extraction method",
                "delta": "Unscored",
            })

        page_scores: list[dict[str, Any]] = []
        for page_number in range(1, page_count + 1):
            page_score = page_confidences.get(page_number)
            page_scores.append({
                "page": page_number,
                "score": round(page_score, 2) if page_score is not None else None,
                "note": "Measured confidence" if page_score is not None else "Not scored",
            })

        impacted: list[dict[str, Any]] = []
        for fk, fv in fields.items():
            if not isinstance(fv, dict):
                continue
            src = fv.get("source") or {}
            if isinstance(src, dict) and src.get("file_id") == fid:
                conf = fv.get("confidence")
                conf_val = round(float(conf), 2) if isinstance(conf, (int, float)) else None
                impacted.append({
                    "field": fk.replace("_", " ").title(),
                    "confidence": conf_val,
                    "status": "Measured" if conf_val is not None else "Not scored",
                })

        recommendation = "Verify extracted values against the source document before adjudication."
        diagnostics.append({
            "file_id": fid,
            "doc_name": name,
            "doc_type": doc_type,
            "classification": f.get("classification") or stored.get("classification") or "unknown",
            "extractor_used": extractor_used,
            "overall_score": score,
            "char_count": char_count,
            "page_count": page_count,
            "source_url": f"/workbench/claims/{claim_id}/files/{fid}",
            "quality_rationale": {
                "score_breakdown": breakdown,
                "routing_reason": routing_reason,
                "page_scores": page_scores,
                "impacted_fields": impacted,
                "agent_recommendation": recommendation,
            },
        })
    return diagnostics


@app.get("/workbench/claims/{claim_id}/view", response_class=HTMLResponse)
def workbench_claim_page(
    claim_id: str,
    user: dict[str, str] = Depends(auth.require_roles(*auth.ROLES)),
) -> str:
    row = database.claim_record(claim_id)
    if not row:
        raise HTTPException(404, "claim_not_found")
    result = _result_from_row(row) or {}
    details = json.loads(row["details_json"]) if row.get("details_json") else {}
    fields = details.get("fields") or {}
    lines = details.get("lines") or []
    files = details.get("files") or []
    flags = details.get("flags") or []
    steps = details.get("calculation_steps") or []
    policy_info = details.get("policy") or {}
    reason_codes = details.get("reason_codes") or []
    llm_handoff = details.get("llm_handoff") or {}
    llm_result = llm_handoff.get("llm_result") or {}
    llm_response = llm_result.get("response") if llm_result.get("status") == "ok" else None
    llm_summary_ready = (
        isinstance(llm_response, dict)
        and isinstance(llm_response.get("executive_summary_en"), str)
        and isinstance(llm_response.get("executive_summary_hi"), str)
    )
    safe_id = html.escape(claim_id)
    decision_raw = str(result.get("decision") or "query").lower()
    decision_labels = {
        "approve": "APPROVE (Ready)",
        "partial": "PARTIAL (Adjusted)",
        "reject": "REJECT (Denied)",
        "query": "QUERY (Action Req.)",
    }
    decision_display = decision_labels.get(decision_raw, decision_raw.upper())
    payable_raw = result.get("payable_amount")
    status_raw = str(row.get("status") or "ready")
    status = _humanize(status_raw)
    policy = html.escape(str(row.get("policy_number") or "—"))
    patient_val = (fields.get("patient_name") or {}).get("value") or (result.get("fields") or {}).get("patient_name") or "Unknown"
    patient_html = html.escape(str(patient_val))
    officer_name = html.escape(str(user.get("username") or "admin"))
    last_eval = html.escape(str(row.get("updated_at") or row.get("created_at") or "—")[:16].replace("T", " "))
    error_code = row.get("error_code")

    doc_diags = _build_document_diagnostics(claim_id, files, fields, lines)
    doc_score_by_id = {d["file_id"]: d["overall_score"] for d in doc_diags}
    doc_name_by_id = {d["file_id"]: d["doc_name"] for d in doc_diags}
    pdfium_text_docs = [d for d in doc_diags if d["extractor_used"] == "PDFium (embedded text)"]
    rapidocr_docs = [d for d in doc_diags if d["extractor_used"] == "RapidOCR (local OCR)"]
    vision_docs = [d for d in doc_diags if d["extractor_used"] == "gpt-4.1-mini Vision"]
    unavailable_docs = [d for d in doc_diags if d["extractor_used"] == "Tier 2 unavailable"]

    conf_values = [
        float(v["confidence"])
        for v in fields.values()
        if isinstance(v, dict) and isinstance(v.get("confidence"), (int, float))
    ]
    if conf_values:
        avg_conf_value = round(sum(conf_values) / len(conf_values), 2)
        avg_conf_display = f"{avg_conf_value:.2f}"
        avg_conf_pct = int(round(avg_conf_value * 100))
        avg_conf_color = "good" if avg_conf_value >= 0.85 else "review" if avg_conf_value >= 0.55 else "low"
    else:
        avg_conf_value = None
        avg_conf_display = "Not scored"
        avg_conf_pct = 0
        avg_conf_color = "low"

    unrecorded_docs = (
        len(doc_diags) - len(pdfium_text_docs) - len(rapidocr_docs)
        - len(vision_docs) - len(unavailable_docs)
    )
    tier_breakdown = (
        f"PDFium text: {len(pdfium_text_docs)} · RapidOCR: {len(rapidocr_docs)} · "
        f"gpt-4.1-mini Vision: {len(vision_docs)} · Tier 2 unavailable: {len(unavailable_docs)} · "
        f"Method not recorded: {unrecorded_docs}"
        if doc_diags else "No documents processed yet"
    )

    total_claimed_val = (fields.get("total_billed") or {}).get("value") or (result.get("fields") or {}).get("total_billed")
    total_claimed_display = _format_money(total_claimed_val) if total_claimed_val is not None else "Not extracted"
    primary_hold = reason_codes[0] if reason_codes else ("TOTAL_MISMATCH" if any(f.get("check_id") == "total_mismatch" for f in flags) else "OFFICER_REVIEW")
    if any(str(code).startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period") for code in reason_codes):
        primary_hold = "Waiting period can't be checked: policy start date not available from the core system"
    if payable_raw is not None:
        payable_main = _format_money(payable_raw)
        payable_sub = "Calculated from extracted charges and applicable policy rules"
    else:
        payable_main = "₹ -- (Held)"
        payable_sub = f"Pending: {html.escape(str(primary_hold))}"

    # Build Eval & Review Flags (both active + passed checks)
    active_check_ids = {str(f.get("check_id") or "").lower() for f in flags}
    eval_checks = [
        ("total_mismatch", "TOTAL_MISMATCH", "Sum of itemized bill lines compared against stated grand total."),
        ("room_rent_cap_exceeded", "ROOM_RENT_CAP_EXCEEDED", "Daily room rent checked against policy limit."),
        ("duplicate_bill", "DUPLICATE_BILL", "SHA-256 invoice hashes checked for duplicates across claims."),
        ("impossible_dates", "IMPOSSIBLE_DATES", "Admission date verified to be on or before discharge date."),
        ("name_age_mismatch", "NAME_AGE_MISMATCH", "Patient name and age consistency checked across documents."),
    ]
    flag_items_html: list[str] = []
    active_flag_count = 0
    passed_count = 0
    active_codes_list: list[str] = []
    for cid, label, desc in eval_checks:
        matched = [f for f in flags if str(f.get("check_id") or "").lower() == cid]
        if matched or (cid == "total_mismatch" and "TOTAL_MISMATCH" in reason_codes) or (cid == "impossible_dates" and "IMPOSSIBLE_DATES" in reason_codes) or (cid == "duplicate_bill" and "DUPLICATE_BILL" in reason_codes) or (cid == "name_age_mismatch" and "NAME_AGE_MISMATCH" in reason_codes):
            active_flag_count += 1
            active_codes_list.append(label)
            sev = "CRITICAL" if cid in {"total_mismatch", "duplicate_bill", "impossible_dates"} else "WARNING"
            sev_cls = "crit" if sev == "CRITICAL" else "warn"
            flag_items_html.append(
                f'<div class="fv-flag"><span class="fv-sev {sev_cls}">{sev}</span> <strong>{label}</strong>'
                f'<div class="muted" style="font-size:.8rem;margin-top:.15rem">{html.escape(desc)}</div></div>'
            )
        else:
            passed_count += 1
            flag_items_html.append(
                f'<div class="fv-flag"><span class="fv-sev pass">PASS</span> <strong>{label}</strong>'
                f'<div class="muted" style="font-size:.8rem;margin-top:.15rem">{html.escape(desc)}</div></div>'
            )
    eval_flag_headline = f"{active_flag_count} Active" if active_flag_count else "0 Active"
    eval_flag_sub = (
        f"{', '.join(active_codes_list[:2])} · {passed_count} passed checks"
        if active_codes_list
        else f"All {passed_count} integrity checks passed"
    )

    exec_conflicts = details.get("cross_document_findings") or []
    exec_hold_detail = ""
    if payable_raw is None:
        if ("CONFLICTING_FIELD" in reason_codes or exec_conflicts) and exec_conflicts:
            c0 = exec_conflicts[0]
            ck = str(c0.get("kind") or "field").replace("_", " ")
            cvals = " vs. ".join(str(v.get("value")) for v in (c0.get("compared_values") or []) if v.get("value") is not None)
            exec_hold_detail = (
                f" — held pending <code>CONFLICTING_FIELD</code>"
                + (f" ({html.escape(ck)}: {html.escape(cvals)})" if cvals else "")
                + ". Next step: verify the conflicting source documents and request clarification or override."
            )
        elif "TOTAL_MISMATCH" in reason_codes:
            exec_hold_detail = " — held pending <code>TOTAL_MISMATCH</code>. Next step: reconcile itemized bill lines against the invoice total."
        elif any(str(r).startswith("POLICY_RULE_UNRESOLVED:") for r in reason_codes):
            exec_hold_detail = f" — held pending <code>{html.escape(str(primary_hold))}</code>. Next step: verify policy rules in the Policy Backing tab."
        else:
            exec_hold_detail = f" — held pending <code>{html.escape(str(primary_hold))}</code>."

    exec_summary = (
        f"Inpatient claim ({total_claimed_display} claimed) across {len(doc_diags)} document(s) "
        f"({len(pdfium_text_docs)} PDFium text, {len(rapidocr_docs)} RapidOCR, "
        f"{len(vision_docs)} gpt-4.1-mini Vision, {len(unavailable_docs)} Tier 2 unavailable, "
        f"{unrecorded_docs} method not recorded). "
        f"Adjudication status is <strong>{html.escape(decision_display)}</strong>"
        + (exec_hold_detail if payable_raw is None else f" with provisional payable {payable_main}.")
    )
    exec_summary_heading = "EXECUTIVE SUMMARY (template-generated):"
    if llm_summary_ready and isinstance(llm_response, dict):
        exec_summary = html.escape(str(llm_response["executive_summary_en"]))
        exec_summary_heading = "EXECUTIVE SUMMARY (gpt-4.1-mini):"

    # Show measured confidence only; extraction methods without a score remain unscored.
    doc_cards_html_parts: list[str] = []
    for d in doc_diags:
        measured_score = d["overall_score"]
        pct = int(round(measured_score * 100)) if measured_score is not None else 0
        score_display = f"{measured_score:.2f}" if measured_score is not None else "Not scored"
        bar_cls = (
            "good" if measured_score >= 0.85 else "review" if measured_score >= 0.55 else "low"
        ) if measured_score is not None else "review"
        qr = d["quality_rationale"]
        bd_li = "".join(
            f'<li>{html.escape(b["factor"])}: <strong>{html.escape(b["delta"])}</strong></li>'
            for b in qr["score_breakdown"]
        )
        page_items = []
        for ps in qr["page_scores"]:
            page_score_display = format(ps["score"], ".2f") if ps["score"] is not None else "Not scored"
            page_items.append(
                f'<li>Page {ps["page"]}: <strong>{page_score_display}</strong> ({html.escape(ps["note"])})</li>'
            )
        pg_li = "".join(page_items)
        impacted_items = []
        for item in qr["impacted_fields"]:
            field_confidence = (
                format(item["confidence"], ".2f")
                if item["confidence"] is not None else "Not scored"
            )
            impacted_items.append(
                f'<li>{html.escape(item["field"])} ({field_confidence} {html.escape(item["status"])})</li>'
            )
        imp_li = "".join(impacted_items) or "<li>No primary fields anchored to this document.</li>"
        pct_label = f"{pct}%" if measured_score is not None else "—"
        doc_cards_html_parts.append(
            f"""<div class="fv-doc-row">
              <div class="fv-doc-meta">
                <strong>{html.escape(d['doc_name'])}</strong>
                <div class="muted" style="font-size:.76rem">{html.escape(d['doc_type'])} · {html.escape(d['extractor_used'])}</div>
              </div>
              <div class="fv-doc-bar">
                <div class="conf-bar"><span class="conf-fill {bar_cls}" style="width:{pct}%"></span></div>
                <span class="conf-num">{pct_label}</span>
              </div>
              <div class="fv-score-wrap" tabindex="0">
                <span class="fv-score-pill {bar_cls}">{score_display}</span>
                <div class="fv-popover" role="tooltip">
                  <div class="fv-pop-title">Extraction Details: {html.escape(d['doc_name'])} ({score_display})</div>
                  <div class="fv-pop-sec"><strong>Measured Confidence</strong><ul>{bd_li}</ul></div>
                  <div class="fv-pop-sec"><strong>Routing Reason</strong><div>{html.escape(qr['routing_reason'])}</div></div>
                  <div class="fv-pop-sec"><strong>Page Breakdown</strong><ul>{pg_li}</ul></div>
                  <div class="fv-pop-sec"><strong>Fields from this document</strong><ul>{imp_li}</ul></div>
                  <div class="fv-pop-sec"><strong>Review note</strong><div>{html.escape(qr['agent_recommendation'])}</div></div>
                </div>
              </div>
            </div>"""
        )
    docs_quality_html = "".join(doc_cards_html_parts) or '<p class="muted">No documents attached to this claim yet.</p>'

    # Extracted Fields & Confidence table
    field_rows_html: list[str] = []
    for key in FIELD_NAMES:
        record = fields.get(key) or {}
        val = record.get("value", (result.get("fields") or {}).get(key))
        display = _format_money(val) if key == "total_billed" else _humanize(val)
        src = record.get("source") or {}
        fid = src.get("file_id") if isinstance(src, dict) else None
        pg = src.get("page") if isinstance(src, dict) else None
        ln = src.get("line") if isinstance(src, dict) else None
        raw_conf = record.get("confidence")
        if isinstance(raw_conf, (int, float)):
            c_val = round(float(raw_conf), 2)
        elif fid and fid in doc_score_by_id and doc_score_by_id[fid] is not None:
            c_val = doc_score_by_id[fid]
        else:
            c_val = None
        c_lbl = (
            "High" if c_val >= 0.85 else "Review" if c_val >= 0.55 else "Low"
        ) if c_val is not None else "Not scored"
        c_cls = (
            "good" if c_val >= 0.85 else "review" if c_val >= 0.55 else "low"
        ) if c_val is not None else "review"
        c_val_display = format(c_val, ".2f") if c_val is not None else "—"
        if fid:
            src_name = html.escape(doc_name_by_id.get(fid, fid[:8]))
            loc = f"p.{pg}" if pg else ""
            if ln:
                loc += f", L{ln}" if loc else f"L{ln}"
            src_label = f"{src_name} ({loc})" if loc else src_name
            action_link = f'<a href="/workbench/claims/{safe_id}/files/{html.escape(fid)}" target="_blank">View source →</a>'
        else:
            src_label = "Not anchored"
            action_link = '<span class="muted">—</span>'
        field_rows_html.append(
            f"<tr><td><strong>{html.escape(key.replace('_', ' ').title())}</strong></td>"
            f"<td>{display}</td>"
            f"<td><span class='fv-score-pill {c_cls}'>{c_val_display} {c_lbl}</span></td>"
            f"<td class='muted'>{src_label}</td>"
            f"<td>{action_link}</td></tr>"
        )
    fields_table_html = "".join(field_rows_html)

    # Map bill line descriptions to their source document/page/line for calculation trail provenance
    line_source_by_desc: dict[str, tuple[str, str | None]] = {}
    for l in lines:
        if not isinstance(l, dict):
            continue
        ldesc = str(l.get("description") or "").strip().casefold()
        ev = l.get("evidence") or {}
        if ldesc and isinstance(ev, dict) and ev.get("file_id"):
            lfid = str(ev["file_id"])
            lsrc_name = doc_name_by_id.get(lfid, lfid[:8])
            loc = f"p.{ev['page']}" if ev.get("page") else ""
            if ev.get("line"):
                loc += f", L{ev['line']}" if loc else f"L{ev['line']}"
            label = f"{lsrc_name} ({loc})" if loc else lsrc_name
            line_source_by_desc[ldesc] = (label, lfid)

    # Calculation Trail table
    calc_rows_html: list[str] = []
    if steps:
        for step in steps[:20]:
            rule_raw = str(step.get("rule_id") or "step").lower()
            desc_raw = str(step.get("line_description") or "").strip()
            desc = html.escape(desc_raw or "—")
            out = _format_money(step.get("output"))
            if rule_raw == "line_payable":
                item_html = f"<strong>{desc}</strong>"
            else:
                rule_lbl = html.escape(rule_raw.replace("_", " ").title())
                item_html = f"<strong>{desc}</strong><div class='muted' style='font-size:.74rem'>{rule_lbl}</div>"

            cref = step.get("clause_ref")
            src_match = line_source_by_desc.get(desc_raw.casefold())
            if isinstance(cref, dict) and (cref.get("section") or cref.get("page")):
                ref_txt = html.escape(f"{cref.get('section', '')} | p.{cref.get('page', '')}".strip(" |"))
                ref_pill = f'<span class="code-pill">{ref_txt}</span>'
            elif src_match:
                src_lbl, src_fid = src_match
                ref_pill = (
                    f'<a class="code-pill" style="text-decoration:none" '
                    f'href="/workbench/claims/{safe_id}/files/{html.escape(src_fid)}" target="_blank">'
                    f'{html.escape(src_lbl)}</a>'
                )
            else:
                ref_pill = '<span class="muted">—</span>'
            calc_rows_html.append(
                f"<tr><td>{item_html}</td>"
                f"<td style='text-align:right;font-weight:650'>{out}</td>"
                f"<td style='text-align:right'>{ref_pill}</td></tr>"
            )
    else:
        calc_rows_html.append(
            f"<tr><td><strong>Claimed Gross Amount</strong></td><td style='text-align:right;font-weight:650'>{total_claimed_display}</td><td style='text-align:right'><span class='code-pill'>extracted</span></td></tr>"
        )
    calc_rows_html.append(
        f"<tr style='background:#f4f9f8'><td><strong>Provisional Payable Amount</strong><div class='muted' style='font-size:.76rem'>{payable_sub}</div></td><td style='text-align:right;font-weight:750'>{payable_main}</td><td style='text-align:right'><span class='code-pill'>calculated</span></td></tr>"
    )
    calc_table_html = "".join(calc_rows_html)

    # Build Hold Rationale & Proposed Next Step for Calculation Trail
    hold_rationale_html = ""
    if payable_raw is None:
        conflicts = details.get("cross_document_findings") or []
        rationale_lines: list[str] = []
        if "CONFLICTING_FIELD" in reason_codes or conflicts:
            for c in conflicts[:3]:
                ckind = str(c.get("kind") or "field").replace("_", " ")
                vals = [
                    f"{v.get('value')} ({doc_name_by_id.get(str(v.get('file_id') or ''), str(v.get('file_id') or '')[:8])}, p.{v.get('page', '?')})"
                    for v in (c.get("compared_values") or [])
                ]
                if vals:
                    rationale_lines.append(f"<strong>Conflicting {html.escape(ckind)}:</strong> " + html.escape(" vs. ".join(vals)))
            if not conflicts:
                rationale_lines.append("<strong>Conflicting field:</strong> One or more extracted fields disagree across uploaded documents.")
            next_step = "Open the conflicting source documents above, verify the true date/name/value, and use <em>Request Clarification</em> or <em>Save &amp; Override</em>."
        elif "TOTAL_MISMATCH" in reason_codes:
            rationale_lines.append("<strong>Total mismatch:</strong> Sum of itemized bill lines differs from the stated grand total by more than ₹1.00.")
            next_step = "Inspect the <em>Bill Lines</em> tab against the invoice image and correct any misread line item before approving."
        elif any(str(r).startswith("POLICY_RULE_UNRESOLVED:") for r in reason_codes):
            rationale_lines.append("<strong>Policy unresolved:</strong> No structured rules file is mapped for this policy yet.")
            next_step = "Assign a mapped policy or verify coverage limits manually in the <em>Policy Backing</em> tab."
        else:
            rationale_lines.append(f"<strong>Hold reason:</strong> {html.escape(str(primary_hold))}")
            next_step = "Review extracted evidence and policy terms before confirming payout."
        hold_rationale_html = (
            '<div class="fv-tab-summary" style="margin:.75rem 0 0;background:#fffaf0;border-color:#f1e4c7;border-left-color:#d97706">'
            '<div><strong>Why Payable is Held:</strong></div>'
            + "".join(f"<div style='margin-top:.2rem'>{line}</div>" for line in rationale_lines)
            + f'<div style="margin-top:.35rem"><strong>Proposed Next Step:</strong> {next_step}</div>'

            '</div>'
        )

    # Bill lines table
    if lines:
        line_rows = [
            f"<tr><td>{html.escape(str(l.get('description') or '—'))}</td>"
            f"<td class='muted'>{html.escape(str(l.get('category') or 'unclassified'))}</td>"
            f"<td style='text-align:right'>{_format_money(l.get('amount'))}</td></tr>"
            for l in lines
        ]
        lines_html = (
            "<table><thead><tr><th>Description</th><th>Category</th><th style='text-align:right'>Amount</th></tr></thead>"
            f"<tbody>{''.join(line_rows)}</tbody></table>"
        )
    else:
        lines_html = '<p class="muted">No bill lines extracted yet.</p>'

    error_banner = ""
    if status_raw == "failed" or error_code:
        error_banner = (
            f'<aside class="banner danger" role="alert"><div>'
            f'<strong>Claim stuck / pipeline failed</strong> '
            f'Error code: <span class="code-pill">{html.escape(str(error_code or "PIPELINE_FAILED"))}</span>'
            f'</div></aside>'
        )

    unresolved_rules = policy_info.get("unresolved_rules") or []
    policy_context = details.get("policy_context") or {}
    policy_sources = policy_context.get("sources") or {}
    claim_type = str(result.get("claim_type") or policy_context.get("claim_type") or "inpatient")
    claim_type_label = "Day-care" if claim_type == "daycare" else "Inpatient"
    network_value = policy_context.get("network_status")
    if network_value is None and row.get("network_status") is not None:
        network_value = bool(row["network_status"])
    network_source = str(policy_context.get("network_status_source") or row.get("network_status_source") or "unknown")
    hospital_name = html.escape(str(policy_context.get("hospital") or "Hospital not identified"))
    if network_value is None:
        network_panel_html = (
            '<section class="fv-tab-summary" style="margin:.75rem 0">'
            f'<strong>Claim type:</strong> {html.escape(claim_type_label)} &nbsp; '
            f'<strong>Hospital:</strong> {hospital_name} &nbsp; '
            '<strong>Network status:</strong> Unknown'
            '<div style="display:flex;gap:.5rem;align-items:center;flex-wrap:wrap;margin-top:.5rem">'
            '<label>Set network status <select id="network-status-select">'
            '<option value="true">Network hospital</option>'
            '<option value="false">Non-network hospital</option>'
            '</select></label>'
            '<input id="network-status-reason" maxlength="1000" placeholder="Reason for confirmation" aria-label="Reason for network status">'
            '<button type="button" class="btn secondary" id="network-status-save">Save and reevaluate</button>'
            '<span class="muted" id="network-status-message" role="status"></span>'
            '</div></section>'
        )
    else:
        network_panel_html = (
            '<section class="fv-tab-summary" style="margin:.75rem 0">'
            f'<strong>Claim type:</strong> {html.escape(claim_type_label)} &nbsp; '
            f'<strong>Hospital:</strong> {hospital_name} &nbsp; '
            f'<strong>Network status:</strong> {"Network" if network_value else "Non-network"} '
            f'<span class="muted">(source: {html.escape(network_source.replace("_", " "))})</span>'
            '</section>'
        )
    source_names = {"core": "core", "card": "card", "simulated core": "simulated core"}
    source_html = "".join(
        f"<li>{html.escape(name.replace('_', ' ').title())}: {html.escape(str(source_names.get(src, src)).title())}</li>"
        for name, src in policy_sources.items()
    )
    simulated_core_note = "<p><strong>Simulated core data</strong> is being used for policy context.</p>" if policy_context.get("simulated_core") else ""
    policy_rows = narrative_view(
        claim_id,
        str(row.get("policy_number") or ""),
        result,
        details,
    ).policy_rows
    policy_rows_html = ""
    if policy_rows:
        policy_rows_html = (
            "<div class='table-wrap'><table><thead><tr><th>Rule</th>"
            "<th>Application</th><th>Policy citation</th></tr></thead><tbody>"
            + "".join(
                "<tr>"
                f"<td>{html.escape(str(rule.get('label') or rule.get('kind') or 'Rule'))}</td>"
                f"<td>{html.escape(str(rule.get('detail') or ''))}</td>"
                f"<td>{html.escape(str(rule.get('ref') or rule.get('section') or '—'))}"
                + (
                    f"<br><span class='muted'>{html.escape(str(rule.get('quote') or ''))}</span>"
                    if rule.get("quote")
                    else ""
                )
                + "</td></tr>"
                for rule in policy_rows
            )
            + "</tbody></table></div>"
        )
    policy_backing_html = (
        f"<p><strong>Policy:</strong> {policy} &nbsp;·&nbsp; <strong>Version:</strong> {html.escape(str(policy_info.get('version') or 'unmapped'))}</p>"
        + simulated_core_note
        + ("<ul style='margin:.4rem 0 0;padding-left:1.25rem'>" + source_html + "</ul>" if source_html else "")
        + (
            "<ul style='margin:.4rem 0 0;padding-left:1.25rem'>"
            + "".join(f"<li>{html.escape(str(u).replace('_', ' '))}</li>" for u in unresolved_rules)
            + "</ul>"
            if unresolved_rules
            else "<p class='muted'>All policy rules resolved and verified.</p>"
        )
        + policy_rows_html
    )

    notice_en = [
        f"Claim: {claim_id} (Policy: {row.get('policy_number') or '—'})",
        f"Decision: {decision_display}",
        f"Payable: {payable_main}",
        f"Active Flags: {', '.join(active_codes_list) if active_codes_list else 'None'}",
    ]
    missing_docs = details.get("missing_documents") or []
    if missing_docs:
        notice_en.append("Missing documents: " + ", ".join(str(item).replace("_", " ") for item in missing_docs))
    notice_hi = [
        f"दावा: {claim_id} (पॉलिसी: {row.get('policy_number') or '—'})",
        f"निर्णय: {decision_display}",
        f"देय राशि: {payable_main}",
        f"सक्रिय फ़्लैग: {', '.join(active_codes_list) if active_codes_list else 'कोई नहीं'}",
    ]
    notice_heading = "Template Notice (EN / HI)"
    notice_disclaimer = (
        "<strong>Template-generated, not LLM-generated:</strong> This bilingual (English &amp; Hindi) preview is assembled from the stored claim result and flags. It is not generated by an LLM; verify its values against the adjudication record before use."
    )
    if llm_summary_ready and isinstance(llm_response, dict):
        notice_heading = "LLM Draft Notice (EN / HI)"
        notice_disclaimer = (
            "<strong>gpt-4.1-mini draft:</strong> Language-only output validated against the immutable deterministic adjudication payload. Decisions and amounts remain unchanged."
        )
        notice_en = [
            str(llm_response["executive_summary_en"]),
            str(llm_response["notice_en"]),
            *[str(item) for item in llm_response.get("clause_explanations") or []],
        ]
        notice_hi = [
            str(llm_response["executive_summary_hi"]),
            str(llm_response["notice_hi"]),
        ]
    notice_en_html = "".join(f"<li>{html.escape(x)}</li>" for x in notice_en)
    notice_hi_html = "".join(f"<li>{html.escape(x)}</li>" for x in notice_hi)

    extra_css = """
    .fv-topbar{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:.75rem;padding:.85rem 1.1rem;background:#fff;border:1px solid var(--line);border-radius:14px;margin-bottom:.9rem;box-shadow:var(--shadow)}
    .fv-topbar-left,.fv-topbar-right{display:flex;flex-wrap:wrap;align-items:center;gap:.65rem}
    .fv-exec{display:flex;justify-content:space-between;align-items:center;gap:1rem;padding:.85rem 1.1rem;background:#edf7f5;border:1px solid #cce7e2;border-left:4px solid var(--teal);border-radius:12px;margin-bottom:.95rem;font-size:.88rem}
    .fv-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.85rem;margin-bottom:1rem;position:relative;z-index:40}
    .fv-kpi{position:relative;background:#fff;border:1px solid var(--line);border-radius:14px;padding:.95rem 1.05rem;box-shadow:0 4px 14px rgba(24,49,61,.03)}
    .fv-kpi:hover,.fv-kpi:focus-within{z-index:80}
    .fv-kpi-head{display:flex;justify-content:space-between;align-items:center;font-size:.7rem;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);font-weight:700}
    .fv-kpi-val{font-size:1.3rem;font-weight:750;margin:.3rem 0 .2rem;letter-spacing:-.02em}
    .fv-kpi-sub{font-size:.76rem;color:var(--muted)}
    .fv-info{position:relative;display:inline-grid;place-items:center;width:1.15rem;height:1.15rem;border-radius:50%;border:1px solid #b9c9cd;color:var(--muted);font-size:.72rem;cursor:help;font-weight:700}
    .fv-info .fv-tip{display:none;position:absolute;right:0;top:1.5rem;z-index:200;width:240px;padding:.65rem .75rem;background:#172b3a;color:#fff;border-radius:10px;font-size:.76rem;font-weight:450;text-transform:none;letter-spacing:0;line-height:1.4;box-shadow:0 12px 28px rgba(0,0,0,.22)}
    .fv-info:hover .fv-tip,.fv-info:focus .fv-tip{display:block}
    .fv-tabs{display:flex;flex-wrap:wrap;gap:1.25rem;border-bottom:1px solid var(--line);margin:0 0 1rem}
    .fv-tab{appearance:none;border:0;background:transparent;padding:.55rem 0;font:inherit;font-size:.86rem;font-weight:650;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px}
    .fv-tab.active{color:var(--teal-deep);border-bottom-color:var(--teal)}
    .fv-tab-summary{padding:.75rem 1rem;margin-bottom:1rem;border-radius:10px;background:#f4f9f8;border:1px solid #d7eae6;border-left:3px solid var(--teal);font-size:.83rem;line-height:1.45;color:var(--ink)}
    .fv-grid{display:grid;grid-template-columns:1.15fr .95fr;gap:1rem;align-items:start}
    .fv-quality-panel{position:relative;z-index:30;overflow:visible}
    .fv-doc-row{position:relative;display:grid;grid-template-columns:1.1fr .75fr auto;gap:.75rem;align-items:center;padding:.72rem .85rem;border:1px solid var(--line);border-radius:11px;margin-bottom:.6rem;background:#fbfdfd;overflow:visible}
    .fv-doc-row:hover,.fv-doc-row:focus-within{z-index:100}
    .fv-doc-bar{display:flex;align-items:center;gap:.45rem}
    .fv-score-wrap{position:relative;outline:none}
    .fv-score-pill{display:inline-block;padding:.2rem .55rem;border-radius:999px;font-size:.76rem;font-weight:700;white-space:nowrap;cursor:help}
    .fv-score-pill.good{background:var(--ok-soft);color:var(--ok)}
    .fv-score-pill.review{background:#fff1e0;color:#b45309}
    .fv-score-pill.low{background:var(--danger-soft);color:var(--danger)}
    .fv-popover{display:none;position:absolute;right:0;top:calc(100% + .35rem);z-index:250;width:300px;padding:.85rem .95rem;background:#fff;border:1px solid var(--line);border-radius:12px;box-shadow:0 16px 38px rgba(21,32,43,.18);font-size:.77rem;line-height:1.45;text-align:left}
    .fv-score-wrap:hover .fv-popover,.fv-score-wrap:focus .fv-popover{display:block}
    .fv-pop-title{font-weight:750;color:var(--ink);padding-bottom:.4rem;margin-bottom:.45rem;border-bottom:1px solid var(--line)}
    .fv-pop-sec{margin-bottom:.45rem}
    .fv-pop-sec ul{margin:.15rem 0 0;padding-left:1.1rem}
    .fv-flag{padding:.65rem .75rem;border:1px solid var(--line);border-radius:10px;margin-bottom:.5rem;background:#fff}
    .fv-sev{display:inline-block;font-size:.66rem;font-weight:800;padding:.14rem .42rem;border-radius:5px;margin-right:.35rem;letter-spacing:.04em}
    .fv-sev.crit{background:var(--danger-soft);color:var(--danger)}
    .fv-sev.warn{background:#fff1e0;color:#b45309}
    .fv-sev.pass{background:var(--ok-soft);color:var(--ok)}
    .fv-chat-fab{position:fixed;right:1.25rem;bottom:1.25rem;z-index:300;border:0;border-radius:999px;padding:.7rem 1.1rem;background:var(--teal);color:#fff;font:inherit;font-size:.86rem;font-weight:700;cursor:pointer;box-shadow:0 12px 28px rgba(8,127,120,.32)}
    .fv-chat-fab:hover{background:var(--teal-deep)}
    .fv-chat-drawer{position:fixed;right:1.25rem;bottom:4.6rem;z-index:310;width:min(380px,calc(100vw - 2rem));height:460px;display:flex;flex-direction:column;background:#fff;border:1px solid var(--line);border-radius:16px;box-shadow:0 20px 50px rgba(21,32,43,.22);overflow:hidden}
    .fv-chat-head{display:flex;justify-content:space-between;align-items:center;gap:.6rem;padding:.75rem 1rem;background:var(--teal-deep);color:#fff;font-size:.86rem;font-weight:700}
    .fv-chat-language{display:flex;align-items:center;gap:.3rem;font-size:.72rem;font-weight:500}
    .fv-chat-language select{max-width:5.2rem;padding:.2rem;border-radius:6px}
    .fv-chat-msgs{flex:1;overflow-y:auto;padding:.8rem;display:flex;flex-direction:column;gap:.55rem;background:#f8fbfb;font-size:.82rem}
    .fv-msg{padding:.55rem .75rem;border-radius:10px;white-space:pre-wrap;line-height:1.45;max-width:92%}
    .fv-msg.user{align-self:flex-end;background:var(--teal);color:#fff}
    .fv-msg.bot{align-self:flex-start;background:#fff;border:1px solid var(--line);color:var(--ink)}
    .fv-msg-mode{display:inline-block;margin-top:.4rem;color:var(--muted);font-size:.69rem}
    .fv-chat-ref{display:inline-block;margin:.15rem .25rem .15rem 0;color:var(--teal-deep);font-size:.72rem}
    .fv-chat-followups{display:flex;flex-wrap:wrap;gap:.3rem;margin-top:.5rem}
    .fv-chat-chips{display:flex;flex-wrap:wrap;gap:.3rem;padding:.4rem .75rem;border-top:1px solid var(--line);background:#fff}
    .fv-chip-btn{border:1px solid var(--line);background:#f4f9f8;color:var(--teal-deep);border-radius:999px;padding:.2rem .55rem;font-size:.72rem;font-weight:650;cursor:pointer}
    .fv-chat-form{display:flex;gap:.45rem;padding:.6rem .75rem;border-top:1px solid var(--line);background:#fff}
    @media(max-width:1050px){.fv-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.fv-grid{grid-template-columns:1fr}}
    @media(max-width:600px){.fv-kpis{grid-template-columns:1fr}}
    """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_id} · Starr Claims Copilot</title>
  <style>{_workbench_css()}{extra_css}</style>
</head>
<body>
  <main class="shell shell-wide">
    <header class="fv-topbar">
      <div class="fv-topbar-left">
        <a class="back" href="/" style="margin:0">← Queue</a>
        <strong style="font-size:1.1rem">{safe_id}</strong>
        <span class="status {html.escape(status_raw)}">{status}</span>
        <span class="chip">Policy: {policy}</span>
        <span class="chip">Patient: {patient_html}</span>
      </div>
      <div class="fv-topbar-right">
        <span class="muted" style="font-size:.82rem">Officer: {officer_name} · Last evaluated: {last_eval}</span>
        <button type="button" class="btn secondary" id="fv-clarify-btn" style="padding:.45rem .8rem;font-size:.82rem">Request Clarification</button>
        <button type="button" class="btn secondary" id="fv-override-btn" style="padding:.45rem .8rem;font-size:.82rem">Save &amp; Override</button>
        <button type="button" class="btn" id="fv-confirm-btn" style="padding:.45rem .85rem;font-size:.82rem">Confirm Recommendation</button>
      </div>
    </header>

    <section class="fv-exec" role="note">
      <div><strong>✦ {exec_summary_heading}</strong> {exec_summary}</div>
      <div>
        <button type="button" class="btn" id="fv-generate-summary">{'Regenerate' if llm_summary_ready else 'Generate'} LLM summary</button>
        <div class="muted" id="fv-summary-status" role="status" style="font-size:.72rem;margin-top:.25rem"></div>
      </div>
      <span class="status {'ready' if payable_raw is not None else 'needs_review'}">{'Ready' if payable_raw is not None else 'Review required'}</span>
    </section>
    {error_banner}

    <section class="fv-kpis" aria-label="Evaluation KPIs">
      <article class="fv-kpi">
        <div class="fv-kpi-head"><span>Decision</span><span class="fv-info" tabindex="0">i<span class="fv-tip">Produced by <strong>PolicyCheckerAgent</strong>. Summarizes deterministic adjudication outcome before officer confirmation.</span></span></div>
        <div class="fv-kpi-val" style="color:var(--warn)">{html.escape(decision_display)}</div>
        <div class="fv-kpi-sub">Action required before final payout</div>
      </article>
      <article class="fv-kpi">
        <div class="fv-kpi-head"><span>Payable</span><span class="fv-info" tabindex="0">i<span class="fv-tip">Based on extracted bill evidence and mapped policy rules. Held whenever required evidence or policy mapping is unresolved.</span></span></div>
        <div class="fv-kpi-val">{payable_main}</div>
        <div class="fv-kpi-sub">{payable_sub}</div>
      </article>
      <article class="fv-kpi">
        <div class="fv-kpi-head"><span>Measured Confidence</span><span class="fv-info" tabindex="0">i<span class="fv-tip">Average of confidence values provided by extractors for sourced fields. Values are not inferred when an extractor provides none.</span></span></div>
        <div class="fv-kpi-val" style="display:flex;align-items:center;gap:.5rem">{html.escape(avg_conf_display)}</div>
        <div class="conf-bar" style="margin:.25rem 0 .35rem"><span class="conf-fill {avg_conf_color}" style="width:{avg_conf_pct}%"></span></div>
        <div class="fv-kpi-sub">{html.escape(tier_breakdown)}</div>
      </article>
      <article class="fv-kpi">
        <div class="fv-kpi-head"><span>Eval Flags</span><span class="fv-info" tabindex="0">i<span class="fv-tip">Produced by <strong>RiskAnalystAgent</strong>. Shows active fraud/consistency alerts alongside checks that passed.</span></span></div>
        <div class="fv-kpi-val" style="color:{'var(--danger)' if active_flag_count else 'var(--ok)'}">{html.escape(eval_flag_headline)}</div>
        <div class="fv-kpi-sub">{html.escape(eval_flag_sub)}</div>
      </article>
    </section>
    {network_panel_html}

    <div class="fv-tabs" role="tablist">
      <button type="button" class="fv-tab active" data-fv-tab="overview">Overview &amp; Audit</button>
      <button type="button" class="fv-tab" data-fv-tab="sources">Source Docs &amp; OCR ({len(doc_diags)})</button>
      <button type="button" class="fv-tab" data-fv-tab="lines">Bill Lines ({len(lines)} items)</button>
      <button type="button" class="fv-tab" data-fv-tab="policy">Policy Backing</button>
      <button type="button" class="fv-tab" data-fv-tab="notice">{'LLM' if llm_summary_ready else 'Template'} Notice (EN/HI)</button>
    </div>

    <div id="fv-panel-overview">
      <div class="fv-tab-summary"><strong>Overview &amp; Audit Summary:</strong> Lists the extraction method for {len(doc_diags)} document(s); measured field confidence is <strong>{html.escape(avg_conf_display)}</strong>. Recommendation: {html.escape(decision_display)}. Integrity checks: {active_flag_count} active / {passed_count} passed.</div>
      <div class="fv-grid">
      <div style="display:grid;gap:1rem">
        <section class="panel fv-quality-panel">
          <h2 style="margin-bottom:.75rem">Document Extraction &amp; Measured Confidence <span class="muted" style="font-size:.82rem;font-weight:500">(ClaimAssessorAgent)</span></h2>
          {docs_quality_html}
        </section>
        <section class="panel">
          <h2 style="margin-bottom:.75rem">Extracted Fields &amp; Confidence</h2>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Field</th><th>Extracted Value</th><th>Confidence</th><th>Source Document</th><th>Action</th></tr></thead>
              <tbody>{fields_table_html}</tbody>
            </table>
          </div>
        </section>
      </div>
      <div style="display:grid;gap:1rem">
        <section class="panel">
          <h2 style="margin-bottom:.75rem">Calculation Trail <span class="muted" style="font-size:.82rem;font-weight:500">(PolicyCheckerAgent)</span></h2>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Line Item / Rule</th><th style="text-align:right">Line Payable</th><th style="text-align:right">Source / Clause</th></tr></thead>
              <tbody>{calc_table_html}</tbody>
            </table>
          </div>
          {hold_rationale_html}
        </section>
        <section class="panel">
          <h2 style="margin-bottom:.75rem">Review &amp; Eval Flags <span class="muted" style="font-size:.82rem;font-weight:500">(RiskAnalystAgent)</span></h2>
          {''.join(flag_items_html)}
        </section>
      </div>
      </div>
    </div>

    <section id="fv-panel-sources" class="panel fv-quality-panel hidden">
      <h2>Source Docs &amp; OCR Diagnostics</h2>
      <div class="fv-tab-summary"><strong>Extraction methods:</strong> {len(pdfium_text_docs)} document(s) used PDFium embedded-text extraction, {len(rapidocr_docs)} used local RapidOCR, and {len(vision_docs)} used gpt-4.1-mini Vision. {len(unavailable_docs)} required Tier 2 but did not have a result; {unrecorded_docs} older record(s) do not retain method metadata. Confidence is shown only when provided by an extractor.</div>
      {docs_quality_html}
    </section>

    <section id="fv-panel-lines" class="panel hidden">
      <h2>Bill Lines ({len(lines)})</h2>
      <div class="fv-tab-summary"><strong>What was done:</strong> Parsed {len(lines)} itemized charge line(s) from bill documents and categorized each (room, nursing, doctor visit, medicine, or unclassified). Totals are checked against the stated grand total ({total_claimed_display}) within ₹1.00 tolerance.</div>
      <div class="table-wrap">{lines_html}</div>
    </section>

    <section id="fv-panel-policy" class="panel hidden">
      <h2>Policy Backing</h2>
      <div class="fv-tab-summary"><strong>What was done &amp; Scoring Rationale:</strong> Matched claim policy <strong>{policy}</strong> against structured rule definitions and clause citations. Any unresolved rule or missing citation automatically holds the payable amount and routes the claim to <code>QUERY</code> so no unverified payout is issued.</div>
      {policy_backing_html}
    </section>

    <section id="fv-panel-notice" class="panel hidden">
      <h2>{notice_heading}</h2>
      <div class="fv-tab-summary">{notice_disclaimer}</div>
      <div class="two-col">
        <div><strong>English</strong><ul style="padding-left:1.25rem;font-size:.88rem">{notice_en_html}</ul></div>
        <div><strong>हिंदी</strong><ul style="padding-left:1.25rem;font-size:.88rem">{notice_hi_html}</ul></div>
      </div>
    </section>

    <section class="panel section" id="actions-section" style="margin-top:1rem" aria-labelledby="actions-title">
      <h2 id="actions-title">Officer Actions</h2>
      <form class="actions" id="action-form">
        <div class="action-row">
          <label class="grow">Action
            <select name="action" id="action-select" required>
              <option value="approve">Approve / Confirm Recommendation</option>
              <option value="query">Request Clarification (Query)</option>
              <option value="request_resubmission">Request Resubmission</option>
              <option value="reject">Reject</option>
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
          <textarea name="reason" rows="2" placeholder="Required for reject, override, and resubmission"></textarea>
        </label>
        <div class="action-row">
          <button class="btn" type="submit">Submit action</button>
          <p class="error" id="action-error" aria-live="polite"></p>
          <p class="muted" id="action-ok" aria-live="polite"></p>
        </div>
      </form>
    </section>
  </main>
  <button type="button" class="fv-chat-fab" id="fv-chat-toggle">✦ Ask Claim Copilot</button>
  <aside class="fv-chat-drawer hidden" id="fv-chat-drawer" aria-label="Claim Copilot Chat">
    <div class="fv-chat-head">
      <span>✦ Claim &amp; Policy Copilot</span>
      <label class="fv-chat-language">Language
        <select id="fv-chat-language" aria-label="Response language">
          <option value="auto">Auto</option><option value="en">English</option><option value="hi">हिंदी</option>
        </select>
      </label>
      <button type="button" id="fv-chat-close" style="background:transparent;border:0;color:#fff;font-size:1rem;cursor:pointer">✕</button>
    </div>
    <div class="fv-chat-msgs" id="fv-chat-msgs">
      <div class="fv-msg bot">Ask me anything about <strong>{safe_id}</strong>'s policy rules, source documents, extracted fields, bill lines, or review flags.</div>
    </div>
    <div class="fv-chat-chips">
      <button type="button" class="fv-chip-btn" data-q="Summarize policy details and unresolved rules">Policy details</button>
      <button type="button" class="fv-chip-btn" data-q="What was extracted from each source document?">Sources</button>
      <button type="button" class="fv-chip-btn" data-q="Why is this claim held or flagged?">Why held?</button>
      <button type="button" class="fv-chip-btn" data-q="List the extracted bill lines">Bill lines</button>
    </div>
    <form class="fv-chat-form" id="fv-chat-form">
      <input id="fv-chat-input" placeholder="Ask about policy or sources…" autocomplete="off" required style="padding:.45rem .65rem;font-size:.82rem">
      <button type="submit" class="btn" id="fv-chat-send" style="padding:.45rem .8rem;font-size:.82rem">Send</button>
    </form>
  </aside>
  <script>
  const claimId = {json.dumps(claim_id)};
  const csrfKey = 'starr_csrf';
  const decisionWrap = document.getElementById('decision-wrap');
  const actionSelect = document.getElementById('action-select');
  const actionError = document.getElementById('action-error');
  const actionOk = document.getElementById('action-ok');
  const summaryButton = document.getElementById('fv-generate-summary');
  const summaryStatus = document.getElementById('fv-summary-status');
  const networkSaveButton = document.getElementById('network-status-save');
  if (networkSaveButton) {{
    networkSaveButton.addEventListener('click', async () => {{
      const networkStatus = document.getElementById('network-status-select').value;
      const reasonInput = document.getElementById('network-status-reason');
      const message = document.getElementById('network-status-message');
      const reason = reasonInput.value.trim();
      if (!reason) {{ message.textContent = 'Add a reason before saving.'; return; }}
      networkSaveButton.disabled = true;
      message.textContent = 'Saving and reevaluating…';
      try {{
        const response = await fetch('/workbench/claims/' + encodeURIComponent(claimId) + '/network-status', {{
          method: 'POST',
          credentials: 'same-origin',
          headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
          body: JSON.stringify({{ network: networkStatus === 'true', reason }}),
        }});
        const data = await response.json().catch(() => ({{}}));
        if (!response.ok) {{ message.textContent = data.detail || 'Could not save network status.'; return; }}
        message.textContent = 'Saved. Reloading…';
        window.location.reload();
      }} catch (_error) {{
        message.textContent = 'Request failed. Try again.';
      }} finally {{
        networkSaveButton.disabled = false;
      }}
    }});
  }}

  summaryButton.addEventListener('click', async () => {{
    summaryButton.disabled = true;
    summaryStatus.textContent = 'Generating and validating language-only draft…';
    try {{
      const response = await fetch('/workbench/claims/' + encodeURIComponent(claimId) + '/generate-summary', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{ 'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '' }},
      }});
      const data = await response.json().catch(() => ({{}}));
      if (!response.ok || data.status !== 'ok') {{
        const detail = data.diagnostic ? ' (' + data.diagnostic + ')' : '';
        summaryStatus.textContent = 'LLM draft unavailable: ' + (data.error || data.status || response.status) + detail;
        return;
      }}
      summaryStatus.textContent = 'Validated. Reloading…';
      window.location.reload();
    }} catch (_error) {{
      summaryStatus.textContent = 'LLM draft request failed. The deterministic decision is unchanged.';
    }} finally {{
      summaryButton.disabled = false;
    }}
  }});

  document.querySelectorAll('.fv-tab').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const t = btn.dataset.fvTab;
      document.querySelectorAll('.fv-tab').forEach((b) => b.classList.toggle('active', b === btn));
      ['overview','sources','lines','policy','notice'].forEach((name) => {{
        document.getElementById('fv-panel-' + name).classList.toggle('hidden', name !== t);
      }});
    }});
  }});

  function jumpToAction(val) {{
    actionSelect.value = val;
    decisionWrap.classList.toggle('hidden', val !== 'override');
    document.getElementById('actions-section').scrollIntoView({{ behavior: 'smooth' }});
  }}
  document.getElementById('fv-clarify-btn').addEventListener('click', () => jumpToAction('query'));
  document.getElementById('fv-override-btn').addEventListener('click', () => jumpToAction('override'));
  document.getElementById('fv-confirm-btn').addEventListener('click', () => jumpToAction('approve'));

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

  const chatDrawer = document.getElementById('fv-chat-drawer');
  const chatMsgs = document.getElementById('fv-chat-msgs');
  const chatInput = document.getElementById('fv-chat-input');
  const chatSend = document.getElementById('fv-chat-send');
  const chatLanguage = document.getElementById('fv-chat-language');
  const chatHistoryKey = 'starr_chat_' + claimId;
  let chatHistory = [];

  try {{
    const savedHistory = JSON.parse(sessionStorage.getItem(chatHistoryKey) || '[]');
    if (Array.isArray(savedHistory)) {{
      chatHistory = savedHistory.filter((turn) =>
        turn && (turn.role === 'user' || turn.role === 'assistant')
        && typeof turn.text === 'string' && turn.text.length <= 2000
      ).slice(-6);
    }}
  }} catch (_error) {{
    chatHistory = [];
  }}

  function appendChat(role, text) {{
    const div = document.createElement('div');
    div.className = 'fv-msg ' + role;
    div.textContent = text;
    chatMsgs.appendChild(div);
    chatMsgs.scrollTop = chatMsgs.scrollHeight;
    return div;
  }}

  function saveChatHistory() {{
    chatHistory = chatHistory.slice(-6).map((turn) => ({{ role: turn.role, text: turn.text.slice(0, 2000) }}));
    sessionStorage.setItem(chatHistoryKey, JSON.stringify(chatHistory));
  }}

  function appendReference(parent, citation) {{
    const label = citation.ref || citation.section || 'Source';
    if (citation.file_id) {{
      const link = document.createElement('a');
      link.className = 'fv-chat-ref';
      link.textContent = label;
      link.href = '/workbench/claims/' + encodeURIComponent(claimId) + '/files/'
        + encodeURIComponent(citation.file_id)
        + (citation.page ? '#page=' + encodeURIComponent(String(citation.page)) : '');
      link.target = '_blank';
      link.rel = 'noopener';
      parent.appendChild(link);
    }} else {{
      const reference = document.createElement('span');
      reference.className = 'fv-chat-ref';
      reference.textContent = label;
      parent.appendChild(reference);
    }}
  }}

  function appendChatResponse(data) {{
    const div = appendChat('bot', '');
    const answer = document.createElement('div');
    answer.textContent = data.sections && data.sections.answer ? data.sections.answer : data.answer;
    div.appendChild(answer);

    const sections = data.sections || {{}};
    if (Array.isArray(sections.breakdown) && sections.breakdown.length) {{
      const list = document.createElement('ul');
      sections.breakdown.forEach((item) => {{
        const li = document.createElement('li');
        li.textContent = item;
        list.appendChild(li);
      }});
      div.appendChild(list);
    }}
    ['policy', 'evidence'].forEach((name) => {{
      (Array.isArray(sections[name]) ? sections[name] : []).forEach((item) => {{
        const line = document.createElement('div');
        line.textContent = [item.label, item.detail, item.text].filter(Boolean).join(': ');
        if (item.ref || item.file_id) appendReference(line, item);
        div.appendChild(line);
      }});
    }});
    (Array.isArray(data.citations) ? data.citations : []).forEach((citation) => {{
      const refs = document.createElement('div');
      appendReference(refs, citation);
      div.appendChild(refs);
    }});

    const mode = document.createElement('span');
    mode.className = 'fv-msg-mode';
    if (data.mode === 'llm') {{
      mode.textContent = (data.provider || 'Microsoft Foundry') + ' · ' + (data.model || 'gpt-4.1-mini');
    }} else {{
      mode.textContent = 'Offline grounded';
      mode.title = 'Fallback: ' + (data.fallback_reason || 'llm_unavailable');
    }}
    div.appendChild(mode);

    if (Array.isArray(data.follow_ups) && data.follow_ups.length) {{
      const followups = document.createElement('div');
      followups.className = 'fv-chat-followups';
      data.follow_ups.forEach((question) => {{
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'fv-chip-btn';
        button.textContent = question;
        button.addEventListener('click', () => askCopilot(question));
        followups.appendChild(button);
      }});
      div.appendChild(followups);
    }}
    chatMsgs.scrollTop = chatMsgs.scrollHeight;
  }}

  async function askCopilot(question) {{
    if (!question.trim()) return;
    const priorHistory = chatHistory.slice(-6);
    appendChat('user', question);
    chatHistory.push({{ role: 'user', text: question.slice(0, 2000) }});
    saveChatHistory();
    chatInput.value = '';
    chatSend.disabled = true;
    try {{
      const res = await fetch('/workbench/claims/' + encodeURIComponent(claimId) + '/chat', {{
        method: 'POST',
        credentials: 'same-origin',
        headers: {{
          'Content-Type': 'application/json',
          'X-CSRF-Token': sessionStorage.getItem(csrfKey) || '',
        }},
        body: JSON.stringify({{
          question,
          history: priorHistory,
          language: chatLanguage.value,
        }}),
      }});
      if (!res.ok) {{
        const detail = await res.json().catch(() => ({{}}));
        appendChat('bot', 'Error: ' + (detail.detail || res.status));
        return;
      }}
      const data = await res.json();
      appendChatResponse(data);
      chatHistory.push({{ role: 'assistant', text: String(data.answer || '').slice(0, 2000) }});
      saveChatHistory();
    }} finally {{
      chatSend.disabled = false;
      chatInput.focus();
    }}
  }}

  document.getElementById('fv-chat-toggle').addEventListener('click', () => chatDrawer.classList.toggle('hidden'));
  document.getElementById('fv-chat-close').addEventListener('click', () => chatDrawer.classList.add('hidden'));
  document.querySelectorAll('.fv-chip-btn').forEach((btn) => {{
    btn.addEventListener('click', () => askCopilot(btn.dataset.q || ''));
  }});
  document.getElementById('fv-chat-form').addEventListener('submit', (e) => {{
    e.preventDefault();
    askCopilot(chatInput.value);
  }});
  chatHistory.forEach((turn) => appendChat(turn.role === 'assistant' ? 'bot' : 'user', turn.text));
  </script>
</body>
</html>"""
