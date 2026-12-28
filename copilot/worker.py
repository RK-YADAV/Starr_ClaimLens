from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import threading
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

from copilot import database
from copilot.evaluate import evaluate_claim
from copilot.correctness_eval import evaluate_correctness
from copilot.tracing import claim_span, set_span_error
from copilot.ingestion import IntakeError, pinned_destination
from copilot.pipeline import extract_document_with_ocr, ocr_storage_json, extraction_document

MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", "25000000"))
DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT_SECONDS", "10"))
_worker_stop = threading.Event()
_worker_thread: threading.Thread | None = None


def _download(url: str, destination: Path) -> tuple[str, str, int, str]:
    host, port, pinned_ip, path = pinned_destination(url)
    request_path = unquote(path)
    if not request_path.startswith("/"):
        request_path = "/" + request_path
    connection = http.client.HTTPConnection(pinned_ip, port, timeout=DOWNLOAD_TIMEOUT)
    try:
        connection.request(
            "GET",
            request_path,
            headers={"Host": host if port == 80 else f"{host}:{port}", "Connection": "close"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"file_download_http_{response.status}")
        content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type not in {
            "application/pdf",
            "image/jpeg",
            "image/png",
            "application/octet-stream",
        }:
            raise ValueError("unsupported_file_content_type")
        length = response.getheader("Content-Length")
        if length and int(length) > MAX_FILE_BYTES:
            raise ValueError("file_too_large")
        total = 0
        with destination.open("wb") as stream:
            while True:
                block = response.read(min(64 * 1024, MAX_FILE_BYTES + 1 - total))
                if not block:
                    break
                total += len(block)
                if total > MAX_FILE_BYTES:
                    raise ValueError("file_too_large")
                stream.write(block)
        if total == 0:
            raise ValueError("empty_file")
        signature = destination.read_bytes()[:8]
        if not (
            signature.startswith(b"%PDF-")
            or signature.startswith(b"\xff\xd8\xff")
            or signature.startswith(b"\x89PNG\r\n\x1a\n")
        ):
            raise ValueError("file_signature_not_supported")
        return content_type, hashlib.sha256(destination.read_bytes()).hexdigest(), total, host
    finally:
        connection.close()


def _safe_filename(url: str, index: int) -> str:
    raw = Path(unquote(urlsplit(url).path)).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", raw)[:100]
    return name or f"document-{index}.bin"


def _stage_start(claim_id: str, file_hash: str, stage: str) -> bool:
    db = database.connect()
    try:
        cursor = db.execute(
            """INSERT OR IGNORE INTO stage_runs(
                   claim_id, file_sha256, stage, stage_version, status, started_at
               ) VALUES (?, ?, ?, 'v1', 'running', ?)""",
            (claim_id, file_hash, stage, database.utcnow()),
        )
        db.commit()
        return cursor.rowcount == 1
    finally:
        db.close()


def _stage_done(claim_id: str, file_hash: str, stage: str, status: str = "complete") -> None:
    db = database.connect()
    try:
        db.execute(
            """UPDATE stage_runs SET status = ?, completed_at = ?
               WHERE claim_id = ? AND file_sha256 = ? AND stage = ? AND stage_version = 'v1'""",
            (status, database.utcnow(), claim_id, file_hash, stage),
        )
        db.commit()
    finally:
        db.close()


def _read_stored_file(row: dict) -> dict:
    path = Path(row["object_path"])
    stored_text = row.get("text_content", "")
    try:
        stored = json.loads(stored_text)
    except (TypeError, json.JSONDecodeError):
        stored = None
    if isinstance(stored, dict) and isinstance(stored.get("pages"), list):
        page_records = stored["pages"]
        if any(
            not isinstance(item, dict)
            or not isinstance(item.get("page"), int)
            or item["page"] < 1
            or not isinstance(item.get("text"), str)
            or not isinstance(item.get("line_provenance", []), list)
            for item in page_records
        ):
            raise ValueError("stored document page data is invalid")
        pages = [(item["page"], item["text"]) for item in page_records]
        provenance = [item.get("line_provenance", []) for item in page_records]
        stored_pages = page_records
        classification = row["classification"]
    else:
        ocr_document, classification = extract_document_with_ocr(path)
        pages = ocr_document.page_tuples
        provenance = [page.line_provenance for page in ocr_document.pages]
        stored_pages = [page.as_dict() for page in ocr_document.pages]
        stored_text = ocr_storage_json(ocr_document)
    return {
        "file_id": row["file_id"],
        "filename": row["filename"],
        "sha256": row["sha256"],
        "classification": classification,
        **extraction_document(row, stored_pages, classification),
    }


def _collect_duplicate_hashes(claim_id: str, current_hashes: list[str]) -> list[dict]:
    if not current_hashes:
        return []
    db = database.connect()
    try:
        rows = db.execute(
            f"""SELECT claim_id, sha256, filename FROM stored_files
                WHERE claim_id != ? AND sha256 IN ({','.join('?' for _ in current_hashes)})""",
            (claim_id, *current_hashes),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def _date_flags(fields: dict, file_ids: list[str]) -> list[dict]:
    admission = fields.get("admission_date", {}).get("value")
    discharge = fields.get("discharge_date", {}).get("value")
    if not admission or not discharge:
        return []
    try:
        start = date.fromisoformat(admission)
        end = date.fromisoformat(discharge)
    except ValueError:
        return []
    if end < start or start > date.today() or end > date.today():
        return [{
            "check_id": "impossible_dates",
            "severity": "review",
            "compared_values": {"admission_date": admission, "discharge_date": discharge},
            "affected_pages": file_ids,
            "status": "open",
        }]
    return []


def process_claim(claim_id: str) -> None:
    with claim_span(
        "claim.worker.process",
        claim_id,
        continue_from_intake=True,
    ) as span:
        try:
            _process_claim(claim_id)
        except Exception as exc:
            set_span_error(span, type(exc).__name__)
            raise


def _process_claim(claim_id: str) -> None:
    trace_started_ns = time.time_ns()
    claim = database.claim_record(claim_id)
    if not claim:
        return
    urls = json.loads(claim["file_urls"])
    root = Path(os.getenv("DATA_DIR", "data")).resolve() / "objects" / claim_id
    root.mkdir(parents=True, exist_ok=True)
    document_rows: list[dict] = []
    seen_hashes: set[str] = set()
    db = database.connect()
    try:
        for index, url in enumerate(urls, start=1):
            # URL validation and destination pinning are repeated inside the worker.
            safe_name = _safe_filename(url, index)
            temporary = root / f"{uuid.uuid4().hex}-{safe_name}"
            try:
                with claim_span(
                    "claim.document.download",
                    claim_id,
                    attributes={"document.index": index},
                ) as span:
                    media_type, file_hash, file_bytes, source_host = _download(url, temporary)
                    span.set_attribute("document.media_type", media_type)
                    span.set_attribute("document.bytes", file_bytes)
                    span.set_attribute("document.sha256_prefix", file_hash[:12])
                    span.set_attribute("document.source_host", source_host)
            except Exception as exc:
                temporary.unlink(missing_ok=True)
                # The outer worker span records the failure without request URLs or file contents.
                raise exc
            if file_hash in seen_hashes:
                temporary.unlink(missing_ok=True)
                continue
            seen_hashes.add(file_hash)
            existing = db.execute(
                "SELECT * FROM stored_files WHERE claim_id = ? AND sha256 = ?",
                (claim_id, file_hash),
            ).fetchone()
            if existing:
                temporary.unlink(missing_ok=True)
                row = dict(existing)
            else:
                file_id = uuid.uuid4().hex
                final_path = root / f"{file_id}-{safe_name}"
                temporary.replace(final_path)
                with claim_span(
                    "claim.document.extract_ocr",
                    claim_id,
                    attributes={"document.index": index, "document.media_type": media_type},
                ) as span:
                    ocr_document, classification = extract_document_with_ocr(final_path)
                    span.set_attribute("document.classification", str(classification))
                    span.set_attribute("document.pages", len(ocr_document.page_tuples))
                    span.set_attribute("document.bytes", final_path.stat().st_size)
                pages = ocr_document.page_tuples
                stored_text = ocr_storage_json(ocr_document)
                db.execute(
                    """INSERT INTO stored_files(
                        file_id, claim_id, filename, object_path, sha256, media_type,
                        classification, text_content, page_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        file_id,
                        claim_id,
                        safe_name,
                        str(final_path),
                        file_hash,
                        media_type,
                        classification,
                        stored_text,
                        max(1, len(pages)),
                        database.utcnow(),
                    ),
                )
                row = {
                    "file_id": file_id,
                    "claim_id": claim_id,
                    "filename": safe_name,
                    "object_path": str(final_path),
                    "sha256": file_hash,
                    "media_type": media_type,
                    "classification": classification,
                    "text_content": stored_text,
                    "page_count": max(1, len(pages)),
                }
            document_rows.append(row)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    documents: list[dict] = []
    for row in document_rows:
        digest = row["sha256"]
        for stage in ("render", "ocr", "classify", "extract"):
            if _stage_start(claim_id, digest, stage):
                _stage_done(claim_id, digest, stage)
        documents.append(_read_stored_file(row))

    hashes = [row["sha256"] for row in document_rows]
    files = [
        {
            "file_id": row["file_id"],
            "filename": row["filename"],
            "sha256": row["sha256"],
            "classification": document["classification"],
            "page_count": row["page_count"],
            "prompt_injection": document.get("prompt_injection"),
            "object_path": row["object_path"],
        }
        for row, document in zip(document_rows, documents)
    ]
    result, details, _ = evaluate_claim(
        claim_id,
        str(claim["policy_number"]),
        documents,
        hashes,
        files=files,
        network_status=(bool(claim["network_status"]) if claim.get("network_status") is not None else None),
        network_status_source=claim.get("network_status_source"),
    )
    details["correctness_evaluation"] = evaluate_correctness(
        claim_id, result, details, trace_since_ns=trace_started_ns
    )
    page_quality = [{"file_id": doc["file_id"], **quality, "handling": "auto"}
                    for doc in documents for quality in doc.get("page_quality", [])]
    details["page_quality"] = page_quality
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
                claim_id,
            ),
        )
        db.commit()
    finally:
        db.close()
    database.append_audit(
        claim_id,
        "system",
        "recommendation_created",
        {
            "decision": result.get("decision"),
            "reason_codes": details.get("reason_codes") or [],
        },
    )


def _worker_loop() -> None:
    poll = float(os.getenv("WORKER_POLL_SECONDS", "1"))
    while not _worker_stop.is_set():
        db = database.connect()
        try:
            row = db.execute(
                """SELECT claim_id, attempts FROM claims WHERE status = 'queued'
                   ORDER BY created_at LIMIT 1"""
            ).fetchone()
            if row:
                claim_id = row["claim_id"]
                changed = db.execute(
                    """UPDATE claims SET status = 'processing', attempts = attempts + 1,
                       updated_at = ?
                       WHERE claim_id = ? AND status = 'queued'""",
                    (database.utcnow(), claim_id),
                ).rowcount
                db.commit()
            else:
                changed = 0
                claim_id = ""
        finally:
            db.close()
        if not changed:
            _worker_stop.wait(poll)
            continue
        try:
            process_claim(claim_id)
        except Exception as exc:
            # Store only a stable error code; never persist document text or credentials.
            message = str(exc)
            safe_codes = {
                "file_too_large",
                "empty_file",
                "unsupported_file_content_type",
                "file_signature_not_supported",
                "file_url_not_allowlisted",
                "file_server_host_not_allowlisted",
                "file_server_dns_failed",
                "file_server_dns_empty",
                "file_server_dns_changed",
                "file_server_address_not_allowed",
                "file_server_address_not_local",
                "file_url_path_not_allowlisted",
            }
            if message in safe_codes:
                code = message.upper()
            elif message.startswith("file_download_http_"):
                code = "FILE_DOWNLOAD_HTTP_ERROR"
            elif isinstance(exc, IntakeError):
                code = "FILE_SERVER_CONFIGURATION_ERROR"
            else:
                code = "PIPELINE_STAGE_FAILED"
            db = database.connect()
            try:
                claim_row = db.execute(
                    "SELECT attempts FROM claims WHERE claim_id = ?", (claim_id,)
                ).fetchone()
                attempts = claim_row["attempts"] if claim_row else 3
                retry = attempts < int(os.getenv("QUEUE_MAX_ATTEMPTS", "3"))
                next_status = "queued" if retry else "failed"
                db.execute(
                    """UPDATE claims SET status = ?, error_code = ?,
                       result_json = NULL, updated_at = ? WHERE claim_id = ?""",
                    (next_status, code, database.utcnow(), claim_id),
                )
                db.commit()
            finally:
                db.close()
            database.append_audit(
                claim_id,
                "system",
                "pipeline_retry" if retry else "pipeline_failed",
                {"reason_code": code, "attempt": attempts},
            )
            if retry:
                delay = min(30, 2 ** max(0, attempts - 1))
                _worker_stop.wait(delay)


def start_worker() -> None:
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    _worker_stop.clear()
    _worker_thread = threading.Thread(target=_worker_loop, name="claims-worker", daemon=True)
    _worker_thread.start()


def stop_worker() -> None:
    _worker_stop.set()
    if _worker_thread and _worker_thread.is_alive():
        _worker_thread.join(timeout=3)
