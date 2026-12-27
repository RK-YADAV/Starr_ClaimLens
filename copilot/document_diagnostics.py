from __future__ import annotations

import json
from typing import Any
from copilot import database
from copilot.guardrails import scan_document_pages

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
        prompt_injection = f.get("prompt_injection") or scan_document_pages(parsed_ocr_pages)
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
            "prompt_injection": prompt_injection,
        })
    return diagnostics

