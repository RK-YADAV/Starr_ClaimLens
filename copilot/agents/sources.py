from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from copilot import narrative
from copilot.narrative import inr
from copilot.plan_rules import plan_for_name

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
    "CLAIM_TYPE_INPATIENT": "Claim type: inpatient",
    "CLAIM_TYPE_DAYCARE": "Claim type: day-care",
    "NETWORK_COPAY_TOTAL_CAP_APPLIED": "Combined co-pay was capped at the policy maximum",
    "POLICY_VERSION_UNRESOLVED:admission_date": "Policy version can't be selected because the admission date is unavailable",
    "DIAGNOSIS_MISSING": "Diagnosis is missing; waiting periods and sub-limits cannot be evaluated",
    "SUM_INSURED_BALANCE_UNVERIFIED": "Remaining sum insured cannot be verified for the admission policy year",
    "DUPLICATE_BILL_CONFLICT": "Bill copies with the same identifier differ; officer review is required",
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


def _policy_rule_rows(details: dict[str, Any]) -> list[dict[str, Any]]:
    policy_context = details.get("policy_context") or {}
    policy_info = details.get("policy") or {}
    admission_date = policy_context.get("admission_date") or (details.get("fields", {}).get("admission_date") or {}).get("value")
    plan = (
        None
        if policy_info.get("version_error")
        else plan_for_name(
            str(policy_context.get("plan_name") or policy_info.get("plan") or ""),
            admission_date=admission_date,
        )
    )
    steps = details.get("calculation_steps") or []
    reason_codes = [str(code) for code in details.get("reason_codes") or []]
    citations = {
        str(c.get("section") or c.get("section_id") or ""): c
        for c in (policy_info.get("citations") or [])
        if isinstance(c, dict)
    }
    rows: list[dict[str, Any]] = []

    def add_row(
        kind: str,
        label: str,
        detail: str,
        section: str | None = None,
        step: dict[str, Any] | None = None,
    ) -> None:
        clause = (step or {}).get("clause_ref") or {}
        section_id = str(section or clause.get("section") or "")
        citation = citations.get(section_id, {})
        document = citation.get("document") or clause.get("document") or ""
        page = citation.get("page") or citation.get("page_number") or clause.get("page")
        quote = citation.get("quote") or citation.get("raw_text") or clause.get("quote") or ""
        reference = " ".join(
            part
            for part in (
                str(document),
                f"p.{page}" if page else "",
                f"§{section_id}" if section_id else "",
            )
            if part
        )
        rows.append(
            {
                "kind": kind,
                "label": label,
                "detail": detail,
                "section": section_id,
                "quote": str(quote),
                "ref": reference,
                "document": str(document) if document else None,
                "page": int(page) if page is not None else None,
            }
        )

    claim_type = str(policy_context.get("claim_type") or "inpatient")
    if claim_type == "daycare":
        add_row(
            "claim_type",
            "Claim type",
            "Day-care treatment; room-rent capping and proportionate room deduction are skipped when the selected policy version includes the M7 day-care rule."
            if plan is not None and plan.day_care_enabled
            else "Day-care evidence was identified; the selected historical policy version remains in force.",
            plan.day_care_clause.section if plan is not None and plan.day_care_enabled and plan.day_care_clause else None,
        )

    room_steps = [s for s in steps if s.get("rule_id") == "room_rent_proportion"]
    if room_steps:
        first = room_steps[0]
        inputs = first.get("inputs") or {}
        rate = _dec(inputs.get("room_rate"))
        limit = _dec(inputs.get("room_limit"))
        ratio = (
            Decimal(str(inputs["ratio"]))
            if inputs.get("ratio") is not None
            else None
        )
        paid_pct = (ratio * Decimal("100")).quantize(CENT) if ratio is not None else None
        linked = ", ".join(str(s.get("line_description") or "") for s in room_steps)
        detail = (
            f"Rate {inr(rate)} per day; limit {inr(limit)} per day; {paid_pct}% paid on linked charges."
            if rate is not None and limit is not None and paid_pct is not None
            else "Room-rent proportional reduction applied to linked charges."
        )
        if linked:
            detail += f" Linked lines: {linked}."
        add_row("room", "Room rent", detail, step=first)
    elif plan is not None and not (plan.day_care_enabled and claim_type == "daycare"):
        room_rate = _dec(policy_context.get("room_rate_per_day"))
        sum_insured = _dec(policy_context.get("sum_insured"))
        is_icu = str(policy_context.get("room_type") or "").casefold() == "icu"
        percentage = plan.room_icu_percent_si if is_icu else plan.room_normal_percent_si
        fixed_limit = plan.room_icu_limit_per_day if is_icu else plan.room_normal_limit_per_day
        limit = (
            (sum_insured * percentage / Decimal("100")).quantize(CENT)
            if percentage is not None and sum_insured is not None
            else fixed_limit
        )
        detail = (
            f"Rate {inr(room_rate)} per day; limit {inr(limit)} per day; no proportional reduction triggered."
            if room_rate is not None and limit is not None
            else "No room-rent proportional reduction was recorded."
        )
        clause = plan.proportion_clause or plan.room_clause
        add_row("room", "Room rent", detail, clause.section if clause else None)

    exclusions = [s for s in steps if s.get("rule_id") == "exclusion"]
    if exclusions:
        names = ", ".join(str(s.get("line_description") or "item") for s in exclusions)
        first = exclusions[0]
        add_row(
            "nonpayable",
            "Non-payable items",
            f"Excluded items: {names}.",
            step=first,
        )
    elif plan is not None:
        configured = ", ".join(plan.non_payable_keywords) or "none configured"
        add_row(
            "nonpayable",
            "Non-payable items",
            f"No non-payable line-item deduction was recorded. Named policy items include: {configured}.",
            plan.non_payable_clause.section if plan.non_payable_clause else None,
        )

    sublimits = [s for s in steps if s.get("rule_id") == "sub_limit"]
    if sublimits:
        first = sublimits[0]
        inputs = first.get("inputs") or {}
        add_row(
            "sublimit",
            "Sub-limit",
            f"Allowed before cap {inr(inputs.get('before_cap'))}; cap {inr(inputs.get('cap'))}; after cap {inr(first.get('output'))}.",
            step=first,
        )
    elif plan is not None:
        detail = (
            f"Cataract cap {inr(plan.cataract_cap_per_eye)} per eye; no sub-limit reduction was recorded."
            if plan.cataract_cap_per_eye is not None
            else "No applicable claim sub-limit is configured."
        )
        add_row(
            "sublimit",
            "Sub-limit",
            detail,
            plan.cataract_clause.section if plan.cataract_clause else None,
        )

    copays = [s for s in steps if s.get("rule_id") == "copay"]
    network_copays = [s for s in steps if s.get("rule_id") == "network_copay"]
    if copays:
        first = copays[0]
        inputs = first.get("inputs") or {}
        base = _dec(inputs.get("allowed"))
        after = _dec(first.get("output"))
        withheld = (base - after) if base is not None and after is not None else None
        add_row(
            "copay",
            "Co-pay",
            f"{inputs.get('percent')}% of allowed charges ({inr(base)} base; {inr(withheld)} withheld).",
            step=first,
        )
    elif plan is not None and not network_copays:
        status = (
            "Eligibility pending because member age is unavailable."
            if "POLICY_CONTEXT_UNAVAILABLE:copay_age" in reason_codes
            else "No co-pay deduction was recorded."
        )
        add_row(
            "copay",
            "Co-pay",
            f"{plan.copay_percent}% co-pay. {status}",
            plan.copay_clause.section if plan.copay_clause else None,
        )
    for step in network_copays:
        inputs = step.get("inputs") or {}
        add_row(
            "network_copay",
            "Network co-pay",
            f"Non-network request {inputs.get('requested_percent')}%; {inputs.get('applied_percent_points')} percentage points applied after age co-pay ({inputs.get('age_percent')}%), total {inputs.get('total_copay_percent')}% under the {inputs.get('total_cap_percent')}% cap.",
            step=step,
        )

    if plan is not None:
        admission = policy_context.get("admission_date")
        start = policy_context.get("policy_start_date")
        diagnosis = " ".join(
            str(policy_context.get(key) or "")
            for key in ("diagnosis", "procedure")
        ).casefold()
        accident = bool(policy_context.get("accident"))
        waiting_steps = [s for s in steps if s.get("rule_id") == "waiting_period"]
        waiting_definitions = (
            (
                "initial_30_days",
                plan.initial_waiting_days > 0 and not accident,
                plan.initial_waiting_days,
                "days",
                plan.initial_waiting_clause,
            ),
            (
                "specific_24_months",
                plan.specific_waiting_months > 0
                and any(term in diagnosis for term in plan.specific_waiting_diagnoses),
                plan.specific_waiting_months,
                "months",
                plan.specific_waiting_clause,
            ),
        )
        for code, applicable, duration, unit, clause in waiting_definitions:
            if not applicable:
                status = "n/a"
            else:
                unavailable = any(
                    reason.startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period:")
                    and (code == "initial_30_days" and reason.endswith(code)
                         or code == "specific_24_months" and not reason.endswith("initial_30_days"))
                    for reason in reason_codes
                )
                matched_step = next(
                    (
                        step for step in waiting_steps
                        if clause is not None
                        and (step.get("clause_ref") or {}).get("section") == clause.section
                    ),
                    None,
                )
                if matched_step:
                    status = "applied"
                elif unavailable or not start or not admission:
                    status = "pending"
                else:
                    try:
                        start_date = date.fromisoformat(str(start))
                        admission_date = date.fromisoformat(str(admission))
                        if code == "initial_30_days":
                            threshold = start_date + timedelta(days=duration)
                        else:
                            index = start_date.month - 1 + duration
                            year = start_date.year + index // 12
                            month = index % 12 + 1
                            threshold = date(
                                year,
                                month,
                                min(start_date.day, monthrange(year, month)[1]),
                            )
                        status = "passed" if admission_date >= threshold else "applied"
                    except ValueError:
                        status = "pending"
            add_row(
                "waiting",
                code.replace("_", " ").title(),
                f"{status.capitalize()}: {duration} {unit}.",
                clause.section if clause else None,
                matched_step if applicable else None,
            )

    return rows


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
    if not policy_rows:
        policy_rows = _policy_rule_rows(details)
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
    file_id: str | None = None
    page: int | None = None


def line_rows(details: dict[str, Any]) -> list[LineRow]:
    raw_lines = details.get("lines") or []
    steps = details.get("calculation_steps") or []
    payable_by_desc: dict[str, list[Decimal]] = {}
    reasons_by_desc: dict[str, list[dict[str, Any]]] = {}
    source_descriptions = {str(line.get("description") or "") for line in raw_lines}
    global_adjustments: list[dict[str, Any]] = []

    for st in steps:
        rid = str(st.get("rule_id") or "")
        desc = str(st.get("line_description") or "")
        out = _dec(st.get("output")) or Decimal("0.00")
        if rid == "line_payable":
            payable_by_desc.setdefault(desc, []).append(out)
        elif rid in {
            "exclusion",
            "room_rent_proportion",
            "waiting_period",
            "sub_limit",
            "copay",
            "network_copay",
        }:
            sec = (st.get("clause_ref") or {}).get("section") or ""
            input_key = {
                "exclusion": "billed",
                "room_rent_proportion": "billed",
                "waiting_period": "before_waiting",
                "sub_limit": "before_cap",
                "copay": "allowed",
                "network_copay": "before_network_copay",
            }[rid]
            in_b = _dec((st.get("inputs") or {}).get(input_key)) or Decimal("0.00")
            cut_amt = (in_b - out).quantize(CENT, rounding=ROUND_HALF_UP)
            reason = {
                "rule_id": rid,
                "label": rid.replace("_", " ").title(),
                "amount": str(cut_amt),
                "section": str(sec),
            }
            if rid in {"sub_limit", "copay"} and desc not in source_descriptions:
                if cut_amt > 0:
                    global_adjustments.append(reason)
            else:
                reasons_by_desc.setdefault(desc, []).append(reason)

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
        reasons = list(reasons_by_desc.get(desc, []))
        if cut > 0:
            reasons.extend(global_adjustments)
        ev = ln.get("evidence") or {}
        fid = str(ev.get("file_id") or "")
        fname = (files_by_id.get(fid) or {}).get("filename") or fid
        pg = ev.get("page")
        lno = ev.get("line")
        ref = " ".join(part for part in (fname, f"p.{pg}" if pg else "", f"L.{lno}" if lno else "") if part)
        conf_raw = ln.get("confidence")
        conf = Decimal(str(conf_raw)) if conf_raw is not None else None
        rows.append(LineRow(
            description=desc,
            category=str(ln.get("category") or "other"),
            billed=billed,
            payable=payable,
            cut=cut,
            reasons=reasons,
            ocr_confidence=conf,
            ref=ref,
            file_id=fid or None,
            page=int(pg) if pg is not None else None,
        ))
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
    in_keys = {"exclusion": "billed", "room_rent_proportion": "billed", "waiting_period": "before_waiting", "sub_limit": "before_cap", "copay": "allowed", "network_copay": "before_network_copay"}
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
        ("network_copay", "Non-network co-pay"),
    ):
        if rid in sums:
            sec = secs.get(rid, "")
            out.append(WaterfallStep(label, sums[rid], f"§{sec}" if sec and not sec.startswith("§") else sec, cits.get(sec, ""), f"Deducted under {label.lower()}"))
    out.append(WaterfallStep("Payable", payable, "", "", "Calculated payable amount"))
    return out
