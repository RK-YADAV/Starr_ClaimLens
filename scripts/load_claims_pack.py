"""Load sample claims from claims_index.json and claims/ using OCR + shared evaluator."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from copilot import database
from copilot.evaluate import evaluate_claim
from copilot.pipeline import extract_document_with_ocr


def load_pack(claim_ids: list[str] | None = None, replace: bool = False) -> None:
    database.init_db()
    index_path = ROOT / "claims_index.json"
    if not index_path.is_file():
        print("claims_index.json not found")
        return
    entries = json.loads(index_path.read_text(encoding="utf-8"))
    if isinstance(entries, dict):
        entries = entries.get("claims") or list(entries.values())
    wanted = {c.upper() for c in claim_ids} if claim_ids else None
    loaded = 0
    for entry in entries:
        cid = str(entry.get("claim_id") or "")
        if not cid or (wanted and cid.upper() not in wanted):
            continue
        pol = str(entry.get("policy_number") or "UNKNOWN")
        cdir = ROOT / "claims" / cid
        if not cdir.is_dir():
            continue
        db = database.connect()
        try:
            existing = db.execute("SELECT claim_id FROM claims WHERE claim_id = ?", (cid,)).fetchone()
            if existing and not replace:
                continue
            if existing and replace:
                db.execute("DELETE FROM stored_files WHERE claim_id = ?", (cid,))
                db.execute("DELETE FROM bill_fingerprints WHERE claim_id = ?", (cid,))
                db.execute("DELETE FROM claims WHERE claim_id = ?", (cid,))
            now = database.utcnow()
            db.execute(
                """INSERT INTO claims(claim_id, policy_number, file_urls, status, created_at, updated_at)
                   VALUES (?, ?, '[]', 'processing', ?, ?)""",
                (cid, pol, now, now),
            )
            db.commit()
        finally:
            db.close()

        docs = []
        hashes = []
        files_meta = []
        db = database.connect()
        try:
            for fpath in sorted(cdir.iterdir()):
                if not fpath.is_file() or fpath.suffix.casefold() not in {".pdf", ".jpg", ".jpeg", ".png"}:
                    continue
                sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
                fid = uuid.uuid4().hex
                ocr_doc, cls = extract_document_with_ocr(fpath)
                stored_json = json.dumps(
                    {
                        "pages": [
                            {
                                "page": p.page,
                                "text": p.text,
                                "method": p.method,
                                "confidence": p.confidence,
                                "line_provenance": p.line_provenance,
                            }
                            for p in ocr_doc.pages
                        ]
                    },
                    ensure_ascii=False,
                )
                db.execute(
                    """INSERT OR IGNORE INTO stored_files(
                        file_id, claim_id, filename, object_path, sha256, media_type,
                        classification, text_content, page_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        fid, cid, fpath.name, str(fpath), sha,
                        "application/pdf" if fpath.suffix.casefold() == ".pdf" else "image/jpeg",
                        cls, stored_json, max(1, len(ocr_doc.pages)), database.utcnow(),
                    ),
                )
                docs.append({
                    "file_id": fid,
                    "filename": fpath.name,
                    "sha256": sha,
                    "classification": cls,
                    "pages": ocr_doc.page_tuples,
                    "page_provenance": [p.line_provenance for p in ocr_doc.pages],
                })
                hashes.append(sha)
                files_meta.append({
                    "file_id": fid,
                    "filename": fpath.name,
                    "sha256": sha,
                    "classification": cls,
                    "page_count": max(1, len(ocr_doc.pages)),
                    "object_path": str(fpath),
                })
            db.commit()
        finally:
            db.close()

        result, details, decision = evaluate_claim(cid, pol, docs, hashes, files=files_meta)
        db = database.connect()
        try:
            db.execute(
                """UPDATE claims SET status = 'ready', result_json = ?, details_json = ?,
                   error_code = NULL, updated_at = ?, recommendation_at = ?
                   WHERE claim_id = ?""",
                (
                    json.dumps(result, ensure_ascii=False, default=str),
                    json.dumps(details, ensure_ascii=False, default=str),
                    database.utcnow(), database.utcnow(), cid,
                ),
            )
            db.commit()
        finally:
            db.close()
        loaded += 1
        print(f"Loaded {cid} ({pol}) -> {decision.decision}")
    print(f"Done. Loaded {loaded} claims.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("claim_ids", nargs="*")
    args = parser.parse_args()
    load_pack(args.claim_ids or None, replace=args.replace)


if __name__ == "__main__":
    main()
