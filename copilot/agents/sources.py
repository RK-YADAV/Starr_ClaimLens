from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from copilot import narrative

CENT = Decimal("0.01")


def _dec(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, Decimal):
        return raw.quantize(CENT, rounding=ROUND_HALF_UP) if raw.is_finite() else None
    try:
        return Decimal(str(raw)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: Decimal | None = None
    line: int | None = None
    bbox: list[float] | None = None


@dataclass(frozen=True)
class OcrPage:
    page: int
    text: str
    lines: list[OcrLine] = field(default_factory=list)


def ocr_pages(text_content: str | None) -> list[OcrPage]:
    """Parse OCR JSON when present; otherwise treat string as page 1 plain text."""
    if not text_content:
        return []
    stripped = text_content.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if isinstance(data, dict) and isinstance(data.get("pages"), list):
                out: list[OcrPage] = []
                for idx, p in enumerate(data["pages"], start=1):
                    if not isinstance(p, dict):
                        continue
                    lines: list[OcrLine] = []
                    for lp in p.get("line_provenance") or []:
                        if not isinstance(lp, dict):
                            continue
                        conf_raw = lp.get("confidence")
                        conf = Decimal(str(conf_raw)) if conf_raw is not None else None
                        lines.append(
                            OcrLine(
                                text=str(lp.get("text") or ""),
                                confidence=conf,
                                line=int(lp["line"]) if lp.get("line") is not None else None,
                                bbox=list(lp["bbox"]) if isinstance(lp.get("bbox"), list) else None,
                            )
                        )
                    out.append(OcrPage(page=int(p.get("page") or idx), text=str(p.get("text") or ""), lines=lines))
                return out
        except (ValueError, TypeError):
            pass
    lines = [OcrLine(text=l, line=i) for i, l in enumerate(stripped.splitlines(), start=1) if l.strip()]
    return [OcrPage(page=1, text=stripped, lines=lines)]


def low_confidence_lines(
    pages: list[OcrPage],
    threshold: Decimal = Decimal("0.90"),
    limit: int = 5,
) -> list[OcrLine]:
    candidates = [ln for p in pages for ln in p.lines if ln.confidence is not None and ln.confidence < threshold]
    candidates.sort(key=lambda ln: ln.confidence or Decimal("0"))
    return candidates[:limit]


_REASON_LABELS: dict[str, str] = {
    "DUPLICATE_BILL": "Duplicate bill within this claim",
    "DUPLICATE_BILL_ACROSS_CLAIMS": "Bill matches another claim in the system",
    "TOTAL_MISMATCH": "Stated bill total differs from line items",
    "IMPOSSIBLE_DATES": "Hospitalisation or bill dates are inconsistent",
    "POLICY_NUMBER_MISMATCH": "Policy number on card differs from claim",
    "INSUFFICIENT_BILL_EVIDENCE": "Insufficient bill evidence to compute payable amount",
    "POLICY_INACTIVE_IN_CORE": "Policy is inactive in the core system",
    "POLICY_NOT_FOUND_IN_CORE": "Policy was not found in the core system",
    "ADMISSION_BEFORE_POLICY_START": "Admission date is before the policy start date",
    "ADMISSION_AFTER_POLICY_END": "Admission date is after the policy end date",
    "AMOUNT_UNREADABLE_INFERRED_FROM_TOTAL": "Amount unreadable and inferred from stated total",
    "BILL_ROWS_UNPAIRED": "Some bill rows could not be paired with amounts",
    "POSSIBLE_TAMPERING_OR_POOR_SCAN": "Possible tampering or poor scan quality",
    "UNCITED_CLAUSE:coverage": "Coverage clause citation is missing",
    "UNCITED_POLICY_RULE:room_rent": "Room rent clause citation is missing",
    "UNCITED_POLICY_RULE:copay": "Co-pay clause citation is missing",
}


def reason_label(code: str) -> str:
    if code in _REASON_LABELS:
        return _REASON_LABELS[code]
    if code.startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period:"):
        name = code.split(":", 2)[2].replace("_", " ")
        return f"Policy start date unavailable to check waiting period ({name})"
    if code.startswith("POLICY_CONTEXT_UNAVAILABLE:"):
        field_name = code.split(":", 1)[1].replace("_", " ")
        return f"Policy context unavailable ({field_name})"
    if code.startswith("DOCUMENT_MISSING:"):
        doc = code.split(":", 1)[1].replace("_", " ")
        return f"Required document missing ({doc})"
    if code.startswith("CORE_POLICY_MISMATCH:"):
        fld = code.split(":", 1)[1].replace("_", " ")
        return f"Core policy record disagrees with card ({fld})"
    if code.startswith("POLICY_RULE_UNRESOLVED:"):
        rule = code.split(":", 1)[1].replace("_", " ")
        return f"Policy rule unresolved ({rule})"
    return code.replace("_", " ").capitalize()


@dataclass(frozen=True)
class NarrativeView:
    executive: dict[str, list[str]]
    checks: list[dict[str, str]]
    issues: list[dict[str, str]]
    notice: dict[str, dict[str, Any]]
    policy_rows: list[dict[str, Any]]


def narrative_view(
    claim_id: str,
    policy_number: str,
    result: dict[str, Any],
    details: dict[str, Any],
    low_lines: list[dict[str, Any]] | None = None,
) -> NarrativeView:
    if hasattr(narrative, "build"):
        raw = narrative.build(claim_id, policy_number, result, details, low_lines=low_lines)
    else:
        raw = narrative.build_narrative(claim_id, policy_number, result, details)

    exec_raw = raw.get("executive") or {}
    executive = {
        "paragraphs": list(exec_raw.get("paragraphs") or []),
        "next_steps": list(exec_raw.get("next_steps") or []),
    }
    checks = [
        {"name": str(c.get("name") or c.get("label") or ""), "status": str(c.get("status") or "info"), "detail": str(c.get("detail") or "")}
        for c in (raw.get("checks") or [])
    ]
    issues: list[dict[str, str]] = []
    for item in raw.get("issues") or []:
        issues.append({
            "code": str(item.get("code") or "generic"),
            "officer": str(item.get("officer") or ""),
            "claimant_en": str(item.get("claimant_en") or item.get("en") or ""),
            "claimant_hi": str(item.get("claimant_hi") or item.get("hi") or ""),
            "next_step": str(item.get("next_step") or item.get("next") or ""),
        })
    notice_raw = raw.get("notice") or {}
    notice = {}
    for lang in ("en", "hi"):
        lr = notice_raw.get(lang) or {}
        notice[lang] = {
            "subject": str(lr.get("subject") or ""),
            "greeting": str(lr.get("greeting") or ""),
            "paragraphs": list(lr.get("paragraphs") or []),
            "deductions": list(lr.get("deductions") or []),
            "requests": list(lr.get("requests") or []),
            "closing": str(lr.get("closing") or ""),
        }
    pol_raw = raw.get("policy") or {}
    policy_rows = list(pol_raw.get("rows") or [])
    return NarrativeView(executive=executive, checks=checks, issues=issues, notice=notice, policy_rows=policy_rows)


@dataclass(frozen=True)
class FlagEvidence:
    check_id: str
    severity: str
    summary: str
    status: str
    items: list[dict[str, Any]]


def _format_ref(entry: Any, files_by_id: dict[str, dict[str, Any]]) -> str:
    if isinstance(entry, dict):
        fid = str(entry.get("file_id") or "")
        fname = (files_by_id.get(fid) or {}).get("filename") or fid or "document"
        pg = entry.get("page")
        return f"{fname} p.{pg}" if pg else str(fname)
    fid = str(entry or "")
    return str((files_by_id.get(fid) or {}).get("filename") or fid or "document")


def flag_evidence(flag: dict[str, Any], files_by_id: dict[str, dict[str, Any]]) -> FlagEvidence:
    cid = str(flag.get("check_id") or "")
    cv = flag.get("compared_values")
    aff = flag.get("affected_pages") or []
    default_ref = _format_ref(aff[0], files_by_id) if aff else ""
    items: list[dict[str, Any]] = []

    if cid == "duplicate_bill":
        if isinstance(cv, dict):
            for entry in cv.get("within_claim") or []:
                items.append({"kind": "duplicate_within", "bill_no": str(entry), "hospital": "", "kept_ref": default_ref, "duplicate_ref": default_ref})
            for entry in cv.get("fingerprint_matches") or []:
                if isinstance(entry, dict):
                    items.append({"kind": "duplicate_across", "bill_no": str(entry.get("bill_no") or ""), "hospital": "", "other_claim_id": str(entry.get("other_claim_id") or ""), "ref": default_ref})
            for entry in cv.get("same_bill_number") or []:
                if isinstance(entry, dict):
                    items.append({"kind": "duplicate_across", "bill_no": str(entry.get("bill_no") or ""), "hospital": str(entry.get("hospital") or ""), "other_claim_id": str(entry.get("claim_id") or ""), "ref": default_ref})
            for entry in cv.get("sha256_matches") or cv.get("same_file_hash") or []:
                if isinstance(entry, dict):
                    items.append({"kind": "same_file_hash", "other_claim_id": str(entry.get("claim_id") or ""), "filename": str(entry.get("filename") or "")})
        elif isinstance(cv, list):
            for entry in cv:
                if isinstance(entry, dict):
                    items.append({"kind": "duplicate_within", "bill_no": str(entry.get("bill_no") or ""), "hospital": str(entry.get("hospital") or ""), "kept_ref": str(entry.get("kept") or default_ref), "duplicate_ref": str(entry.get("duplicate") or default_ref)})
    elif cid == "name_age_mismatch" and isinstance(cv, dict):
        fld = str(cv.get("field") or "patient_name")
        vals = [{"value": str(v), "document": "", "ref": default_ref} for v in (cv.get("values") or [])]
        items.append({"kind": "name_age", "field": fld, "values": vals})
    elif cid == "impossible_dates" and isinstance(cv, dict):
        items.append({"kind": "dates", "admission": str(cv.get("admission_date") or ""), "discharge": str(cv.get("discharge_date") or ""), "bill_date": str(cv.get("bill_date") or ""), "per_document": []})
    elif cid == "total_mismatch":
        entries = cv if isinstance(cv, list) else ([cv] if isinstance(cv, dict) else [])
        for e in entries:
            if isinstance(e, dict):
                st = _dec(e.get("stated_total"))
                ls = _dec(e.get("line_sum") or e.get("line_total"))
                diff = (st - ls).quantize(CENT, rounding=ROUND_HALF_UP) if (st is not None and ls is not None) else None
                items.append({"kind": "total", "bill_no": str(e.get("bill_no") or ""), "stated_total": str(st) if st is not None else "", "line_total": str(ls) if ls is not None else "", "difference": str(diff) if diff is not None else "", "ref": str(e.get("file") or default_ref)})
    elif cid == "possible_tampering":
        entries = cv if isinstance(cv, list) else []
        for e in entries:
            items.append({"kind": "quality", "text": str(e), "line": None, "confidence": None, "ref": default_ref})

    return FlagEvidence(
        check_id=cid,
        severity=str(flag.get("severity") or "review"),
        summary=str(flag.get("summary") or ""),
        status=str(flag.get("status") or "open"),
        items=items,
    )


@dataclass(frozen=True)
class LineRow:
    description: str
    category: str
    billed: Decimal
    payable: Decimal
    cut: Decimal
    reasons: list[dict[str, Any]]
    ocr_confidence: Decimal | None
    ref: str


def line_rows(details: dict[str, Any]) -> list[LineRow]:
    raw_lines = details.get("lines") or []
    steps = details.get("calculation_steps") or []
    payable_by_desc: dict[str, list[Decimal]] = {}
    reasons_by_desc: dict[str, list[dict[str, Any]]] = {}

    for st in steps:
        rid = str(st.get("rule_id") or "")
        desc = str(st.get("line_description") or "")
        out = _dec(st.get("output")) or Decimal("0.00")
        if rid == "line_payable":
            payable_by_desc.setdefault(desc, []).append(out)
        elif rid in {"exclusion", "room_rent_proportion", "waiting_period"}:
            sec = (st.get("clause_ref") or {}).get("section") or ""
            in_b = _dec((st.get("inputs") or {}).get("billed" if rid != "waiting_period" else "before_waiting")) or Decimal("0.00")
            cut_amt = (in_b - out).quantize(CENT, rounding=ROUND_HALF_UP)
            reasons_by_desc.setdefault(desc, []).append({"rule_id": rid, "label": rid.replace("_", " ").title(), "amount": str(cut_amt), "section": str(sec)})

    rows: list[LineRow] = []
    used_idx: dict[str, int] = {}
    files_by_id = {str(f.get("file_id") or ""): f for f in (details.get("files") or [])}
    for ln in raw_lines:
        desc = str(ln.get("description") or "")
        billed = _dec(ln.get("amount")) or Decimal("0.00")
        i = used_idx.get(desc, 0)
        used_idx[desc] = i + 1
        p_list = payable_by_desc.get(desc) or []
        payable = p_list[i] if i < len(p_list) else billed
        cut = (billed - payable).quantize(CENT, rounding=ROUND_HALF_UP)
        ev = ln.get("evidence") or {}
        fid = str(ev.get("file_id") or "")
        fname = (files_by_id.get(fid) or {}).get("filename") or fid
        pg = ev.get("page")
        lno = ev.get("line")
        ref = " ".join(part for part in (fname, f"p.{pg}" if pg else "", f"L.{lno}" if lno else "") if part)
        conf_raw = ln.get("confidence")
        conf = Decimal(str(conf_raw)) if conf_raw is not None else None
        rows.append(LineRow(description=desc, category=str(ln.get("category") or "other"), billed=billed, payable=payable, cut=cut, reasons=reasons_by_desc.get(desc, []), ocr_confidence=conf, ref=ref))
    return rows


@dataclass(frozen=True)
class WaterfallStep:
    label: str
    amount: Decimal
    section: str
    quote: str
    plain_reason: str


def waterfall(details: dict[str, Any], result: dict[str, Any]) -> list[WaterfallStep]:
    billed = _dec((result.get("fields") or {}).get("total_billed")) or Decimal("0.00")
    payable = _dec(result.get("payable_amount")) or Decimal("0.00")
    steps = details.get("calculation_steps") or []
    cits = {str(c.get("section") or ""): str(c.get("quote") or "") for c in ((details.get("policy") or {}).get("citations") or [])}

    sums: dict[str, Decimal] = {}
    secs: dict[str, str] = {}
    in_keys = {"exclusion": "billed", "room_rent_proportion": "billed", "waiting_period": "before_waiting", "sub_limit": "before_cap", "copay": "allowed"}
    for st in steps:
        rid = str(st.get("rule_id") or "")
        ik = in_keys.get(rid)
        if not ik:
            continue
        b = _dec((st.get("inputs") or {}).get(ik)) or Decimal("0.00")
        a = _dec(st.get("output")) or Decimal("0.00")
        cut = (b - a).quantize(CENT, rounding=ROUND_HALF_UP)
        if cut > 0:
            sums[rid] = sums.get(rid, Decimal("0.00")) + cut
            secs[rid] = str((st.get("clause_ref") or {}).get("section") or secs.get(rid, ""))

    out = [WaterfallStep("Billed total", billed, "", "", "Sum of bill line items")]
    for rid, label in (
        ("exclusion", "Non-payable items"),
        ("room_rent_proportion", "Room rent proportion"),
        ("waiting_period", "Waiting period"),
        ("sub_limit", "Sub-limit cap"),
        ("copay", "Co-pay"),
    ):
        if rid in sums:
            sec = secs.get(rid, "")
            out.append(WaterfallStep(label, sums[rid], f"§{sec}" if sec and not sec.startswith("§") else sec, cits.get(sec, ""), f"Deducted under {label.lower()}"))
    out.append(WaterfallStep("Payable", payable, "", "", "Calculated payable amount"))
    return out
