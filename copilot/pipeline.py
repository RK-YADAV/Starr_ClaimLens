from __future__ import annotations

import hashlib
import json
import difflib
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from copilot.models import (
    BillLine,
    ClaimFacts,
    Evidence,
    FieldValue,
    FIELD_NAMES,
)
from copilot.ocr import OcrDocumentResult, run_ocr
from copilot.guardrails import scan_document_pages
from copilot.tracing import claim_span

MONEY_RE = re.compile(r"(?:₹|INR|Rs\.?\s*)?\s*([\d,]+(?:\.\d{1,2})?)", re.I)
DATE_RE = re.compile(
    r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|"
    r"\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b"
)


def extract_document(path: Path) -> tuple[list[tuple[int, str]], str, bool]:
    result = run_ocr(path)
    text = result.full_text
    category = classify(text, path.name)
    return result.page_tuples, category, result.available


def extract_document_with_ocr(path: Path) -> tuple[OcrDocumentResult, str]:
    """Run the OCR layer on a document and return rich OCR metadata + classification."""
    result = run_ocr(path)
    category = classify(result.full_text, path.name)
    return result, category


def ocr_storage_json(ocr_doc: OcrDocumentResult) -> str:
    return json.dumps({"engine": ocr_doc.engine, "pages": [
        {"page": p.page, "text": p.text, "method": p.method, "confidence": p.confidence,
         "quality_score": p.quality_score, "quality_band": p.quality_band, "dpi": p.dpi,
         "line_provenance": p.line_provenance} for p in ocr_doc.pages]}, ensure_ascii=False)


def extraction_document(row: dict, pages: list[dict], classification: str) -> dict:
    confidence_by_page: list[float] = []
    for page in pages:
        score = page.get("confidence")
        if not isinstance(score, (int, float)):
            line_scores = [
                line.get("confidence")
                for line in page.get("line_provenance", [])
                if isinstance(line, dict)
                and isinstance(line.get("confidence"), (int, float))
            ]
            score = sum(line_scores) / len(line_scores) if line_scores else None
        if isinstance(score, (int, float)):
            confidence_by_page.append(float(score))
    ocr_confidence = (
        round(sum(confidence_by_page) / len(confidence_by_page), 2)
        if confidence_by_page
        else None
    )
    claim_id = row.get("claim_id")
    if isinstance(claim_id, str) and claim_id:
        with claim_span(
            "claim.document.prompt_injection_scan",
            claim_id,
            attributes={"document.pages": len(pages)},
        ) as span:
            prompt_injection = scan_document_pages(pages)
            span.set_attribute("guardrail.status", prompt_injection["status"])
            span.set_attribute("guardrail.pages.scanned", prompt_injection["pages_scanned"])
            span.set_attribute("guardrail.pages.flagged", len(prompt_injection["findings"]))
            span.set_attribute("document.ocr.confidence.scored", ocr_confidence is not None)
            if ocr_confidence is not None:
                span.set_attribute("document.ocr.confidence", ocr_confidence)
    else:
        prompt_injection = scan_document_pages(pages)
    return {"file_id": row["file_id"], "filename": row["filename"], "sha256": row["sha256"],
            "classification": classification,
            "prompt_injection": prompt_injection,
            "pages": [(p["page"], p["text"]) for p in pages],
            "page_provenance": [p.get("line_provenance", []) for p in pages],
            "page_quality": [{"page": p["page"], "score": p.get("quality_score"),
                              "band": p.get("quality_band", "unscored"), "method": p.get("method")}
                             for p in pages],
            "page_count": max(1, len(pages)), "object_path": row.get("object_path")}


def classify(text: str, filename: str) -> str:
    from copilot.structured import classify_page
    return classify_page(f"{filename}\n{text}") if text.strip() else "unknown"


def _first_match(text: str, patterns: list[str]) -> tuple[str | None, str | None]:
    for pattern in patterns:
        match = re.search(pattern, text, re.I | re.M)
        if match:
            return match.group(1).strip(" \t:,-."), match.group(0).strip()
    return None, None


def _as_money(value: str | None) -> Decimal | None:
    if not value:
        return None
    try:
        return Decimal(value.replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def extract_facts(
    documents: list[dict[str, Any]], hashes: list[str]
) -> tuple[ClaimFacts, dict[str, Any], list[str]]:
    text_pages: list[tuple[str, int, str, str]] = []
    line_sources: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for document in documents:
        provenance_by_page = document.get("page_provenance", [])
        for page_index, (page_number, text) in enumerate(document["pages"]):
            text_pages.append(
                (
                    document["file_id"],
                    page_number,
                    document["classification"],
                    text,
                )
            )
            if page_index < len(provenance_by_page):
                page_lines = provenance_by_page[page_index]
                if isinstance(page_lines, list):
                    line_sources[(document["file_id"], page_number)] = page_lines
    combined = "\n".join(row[3] for row in text_pages)
    issues: list[str] = []
    if not any(row[2] == "bill" for row in text_pages):
        issues.append("DOCUMENT_TYPE_UNKNOWN:BILL")
    if not any(row[2] == "discharge" for row in text_pages):
        issues.append("DOCUMENT_TYPE_UNKNOWN:DISCHARGE")
    if not text_pages or not any(text.strip() for *_, text in text_pages):
        issues.append("OCR_UNAVAILABLE_OR_NO_TEXT")

    def source_line_geometry(
        file_id: str, page: int, line_number: int
    ) -> tuple[int, list[float] | None]:
        source_lines = line_sources.get((file_id, page), [])
        if line_number > len(source_lines):
            return line_number, None
        source = source_lines[line_number - 1]
        if not isinstance(source, dict):
            return line_number, None
        source_line = source.get("line")
        source_line = source_line if isinstance(source_line, int) else line_number
        raw_bbox = source.get("bbox")
        bbox = (
            [float(value) for value in raw_bbox]
            if isinstance(raw_bbox, list)
            and all(isinstance(value, (int, float)) for value in raw_bbox)
            else None
        )
        return source_line, bbox

    def evidence_for(matched: str | None) -> Evidence | None:
        if not matched:
            return None
        for file_id, page, _, text in text_pages:
            for line_number, line in enumerate(text.splitlines(), start=1):
                if matched.casefold() in line.casefold():
                    source_line, bbox = source_line_geometry(
                        file_id, page, line_number
                    )
                    return Evidence(
                        file_id=file_id,
                        page=page,
                        excerpt=matched[:240],
                        bbox=bbox,
                        line=source_line,
                    )
        return None

    patterns = {
        "patient_name": [
            r"(?:patient|member|name)\s*(?:name)?\s*[:\-]\s*([A-Za-z][A-Za-z .'-]{2,60})",
        ],
        "admission_date": [
            r"(?:date of admission|admission date|admitted on)\s*[:\-]?\s*"
            r"(" + DATE_RE.pattern[2:-2] + r")",
        ],
        "discharge_date": [
            r"(?:date of discharge|discharge date|discharged on)\s*[:\-]?\s*"
            r"(" + DATE_RE.pattern[2:-2] + r")",
        ],
        "diagnosis": [
            r"(?:final )?diagnosis\s*[:\-]\s*([^\r\n]{3,100})",
        ],
        "total_billed": [
            r"(?:grand total|total billed|total bill|net amount|bill total|total amount)"
            r"\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([\d,]+(?:\.\d{1,2})?)",
        ],
    }
    fields: dict[str, FieldValue] = {}
    for key in FIELD_NAMES:
        value, excerpt = _first_match(combined, patterns[key])
        normalized: Any = value
        if key == "total_billed":
            normalized = _as_money(value)
        elif key in ("admission_date", "discharge_date") and value:
            normalized = _normalise_date(value)
        source = evidence_for(excerpt)
        if normalized is None or source is None:
            issues.append(f"QUALITY_LOW_CONFIDENCE:{key}")
        fields[key] = FieldValue(
            value=normalized,
            provenance="extracted",
            confidence=None,
            source=source,
            review_required=(normalized is None or source is None),
        )

    lines: list[BillLine] = []
    for file_id, page, category, text in text_pages:
        if category != "bill":
            continue
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            amounts = list(MONEY_RE.finditer(raw_line))
            if not amounts:
                continue
            match = amounts[-1]
            description = raw_line[: match.start()].strip(" \t:|.-")
            amount = _as_money(match.group(1))
            if not description or amount is None or len(description) > 100:
                continue
            normalized_description = re.sub(r"\s+", " ", description).casefold()
            if re.search(
                r"\b(total|subtotal|grand total|amount due|"
                r"admission date|discharge date|date of admission|date of discharge|"
                r"admitted on|discharged on|patient name|member name|diagnosis|"
                r"invoice date|bill date|policy number|member id|patient id)\b",
                normalized_description,
            ):
                continue
            line_category = _line_category(normalized_description)
            source_line, bbox = source_line_geometry(file_id, page, line_number)
            lines.append(
                BillLine(
                    description=description,
                    amount=amount,
                    category=line_category,
                    evidence=Evidence(
                        file_id=file_id,
                        page=page,
                        excerpt=raw_line[:240],
                        bbox=bbox,
                        line=source_line,
                    ),
                    confidence=None,
                    review_required=True,
                )
            )
    if lines:
        line_total = sum((line.amount for line in lines), Decimal("0"))
        declared = fields["total_billed"].value
        if isinstance(declared, Decimal) and abs(line_total - declared) > Decimal("1.00"):
            issues.append("TOTAL_MISMATCH")
    facts = ClaimFacts(
        fields=fields,
        lines=lines,
        reason_codes=list(dict.fromkeys(issues)),
        file_hashes=hashes,
    )
    cross_document_findings = _cross_document_findings(text_pages)
    if any(item["kind"] in {"patient_name", "admission_date", "discharge_date"} for item in cross_document_findings):
        facts.evidence_conflicts.append("CONFLICTING_FIELD")
    if any(item["kind"] in {"patient_name", "age"} for item in cross_document_findings):
        facts.reason_codes.append("NAME_AGE_MISMATCH")
    details = {
        "fields": {
            key: {
                "value": str(item.value) if isinstance(item.value, Decimal) else item.value,
                "provenance": item.provenance,
                "confidence": item.confidence,
                "source": item.source.__dict__ if item.source else None,
                "review_required": item.review_required,
            }
            for key, item in fields.items()
        },
        "lines": [
            {
                "description": line.description,
                "amount": str(line.amount),
                "category": line.category,
                "evidence": line.evidence.__dict__ if line.evidence else None,
                "confidence": line.confidence,
                "review_required": line.review_required,
            }
            for line in lines
        ],
        "pipeline_reasons": list(dict.fromkeys(issues)),
        "cross_document_findings": cross_document_findings,
    }
    return facts, details, list(dict.fromkeys(issues))


def _cross_document_findings(
    text_pages: list[tuple[str, int, str, str]]
) -> list[dict[str, Any]]:
    from collections import defaultdict

    documents: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for file_id, page, _kind, text in text_pages:
        documents[file_id].append((page, text))
    values: list[dict[str, Any]] = []
    for file_id, pages in documents.items():
        text = "\n".join(page_text for _, page_text in pages)
        name, _ = _first_match(text, [
            r"(?:patient|member|name)\s*(?:name)?\s*[:\-]\s*([A-Za-z][A-Za-z .'-]{2,60})",
        ])
        age, _ = _first_match(text, [
            r"(?:age|aged)\s*[:\-]?\s*(\d{1,3})\s*(?:years?|yrs?)?\b",
            r"\b(\d{1,3})\s*(?:years?|yrs?)\s*old\b",
        ])
        admission, _ = _first_match(text, [
            r"(?:date of admission|admission date|admitted on)\s*[:\-]?\s*"
            r"(" + DATE_RE.pattern[2:-2] + r")",
        ])
        discharge, _ = _first_match(text, [
            r"(?:date of discharge|discharge date|discharged on)\s*[:\-]?\s*"
            r"(" + DATE_RE.pattern[2:-2] + r")",
        ])
        values.append(
            {
                "file_id": file_id,
                "page": pages[0][0] if pages else None,
                "patient_name": name,
                "age": age,
                "admission_date": _normalise_date(admission) if admission else None,
                "discharge_date": _normalise_date(discharge) if discharge else None,
            }
        )
    findings: list[dict[str, Any]] = []
    for field in ("patient_name", "age", "admission_date", "discharge_date"):
        observed = [item for item in values if item[field] is not None]
        for index, first in enumerate(observed):
            for other in observed[index + 1:]:
                a, b = first[field], other[field]
                mismatch = False
                if field == "patient_name":
                    mismatch = difflib.SequenceMatcher(
                        None, a.casefold().strip(), b.casefold().strip()
                    ).ratio() < 0.85
                elif field == "age":
                    try:
                        mismatch = abs(int(a) - int(b)) > 1
                    except ValueError:
                        mismatch = False
                else:
                    mismatch = a != b
                if mismatch:
                    findings.append(
                        {
                            "kind": field,
                            "compared_values": [
                                {"value": a, "file_id": first["file_id"], "page": first["page"]},
                                {"value": b, "file_id": other["file_id"], "page": other["page"]},
                            ],
                        }
                    )
    return findings


def _normalise_date(value: str) -> str | None:
    from datetime import datetime

    for fmt in (
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d %b %Y",
        "%d %B %Y",
    ):
        try:
            return datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _line_category(description: str) -> str:
    if "room" in description or "bed charge" in description:
        return "room"
    if "nurs" in description:
        return "nursing"
    if "doctor" in description or "consult" in description:
        return "doctor_visit"
    if "medicine" in description or "pharmacy" in description:
        return "medicine"
    return "unclassified"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
