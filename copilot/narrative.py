from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

CENT = Decimal("0.01")


def inr(value: Decimal | str | int | float | None) -> str:
    """Format an amount in Indian digit grouping (e.g. ₹50,00,000)."""
    if value is None or value == "":
        return "—"
    try:
        d = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return f"₹{value}"
    neg = d < 0
    d = abs(d)
    whole, frac = f"{d:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        grouped = ",".join(parts) + "," + tail
    else:
        grouped = whole
    sign = "-" if neg else ""
    if frac == "00":
        return f"{sign}₹{grouped}"
    return f"{sign}₹{grouped}.{frac}"


@dataclass
class ClaimView:
    claim_id: str
    policy_number: str
    result: dict[str, Any]
    details: dict[str, Any]

    @property
    def fields(self) -> dict[str, Any]:
        return self.result.get("fields") or {}

    @property
    def ctx(self) -> dict[str, Any]:
        return self.details.get("policy_context") or {}

    @property
    def bills(self) -> list[dict[str, Any]]:
        return self.details.get("bills") or []

    @property
    def steps(self) -> list[dict[str, Any]]:
        return self.details.get("calculation_steps") or []

    @property
    def flags(self) -> list[dict[str, Any]]:
        return self.details.get("flags") or []

    @property
    def reason_codes(self) -> list[str]:
        return self.details.get("reason_codes") or []

    @property
    def policy(self) -> dict[str, Any]:
        return self.details.get("policy") or {}

    @property
    def decision(self) -> str:
        return str(self.result.get("decision") or "query").casefold()

    @property
    def payable(self) -> Decimal | None:
        raw = self.result.get("payable_amount")
        if raw is None or raw == "":
            return None
        try:
            return Decimal(str(raw)).quantize(CENT, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None

    @property
    def billed(self) -> Decimal | None:
        raw = self.fields.get("total_billed")
        if raw is None or raw == "":
            return None
        try:
            return Decimal(str(raw)).quantize(CENT, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None


def deductions(view: ClaimView) -> dict[str, Decimal]:
    totals: dict[str, Decimal] = {}
    source_keys = {
        "exclusion": "billed",
        "room_rent_proportion": "billed",
        "sub_limit": "before_cap",
        "waiting_period": "before_waiting",
        "copay": "allowed",
    }
    for step in view.steps:
        rid = str(step.get("rule_id") or "")
        in_key = source_keys.get(rid)
        if not in_key:
            continue
        raw_before = (step.get("inputs") or {}).get(in_key)
        raw_after = step.get("output")
        try:
            cut = (Decimal(str(raw_before)) - Decimal(str(raw_after))).quantize(CENT, rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError):
            continue
        if cut > 0:
            totals[rid] = totals.get(rid, Decimal("0.00")) + cut
    return totals


def _nights(adm: str | None, dis: str | None) -> int | None:
    if not adm or not dis:
        return None
    try:
        d = (date.fromisoformat(str(dis)) - date.fromisoformat(str(adm))).days
        return d if d >= 0 else None
    except ValueError:
        return None


def _build_checks(view: ClaimView) -> list[dict[str, Any]]:
    files = view.details.get("files") or []
    flag_ids = {f.get("check_id") for f in view.flags}
    reasons = set(view.reason_codes)
    adm = view.fields.get("admission_date")
    dis = view.fields.get("discharge_date")
    pol_ok = "POLICY_NUMBER_MISMATCH" not in reasons
    plan_ok = bool(view.policy.get("plan"))
    core_p = view.details.get("core_policy")
    wp_pending = any(r.startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period") for r in reasons)

    return [
        {"id": "docs", "label": "Documents received", "status": "pass" if files else "warn", "detail": f"{len(files)} file(s) attached"},
        {"id": "ocr", "label": "OCR quality", "status": "warn" if "possible_tampering" in flag_ids else "pass", "detail": "No low-confidence amounts" if "possible_tampering" not in flag_ids else "Low-confidence amount(s) flagged"},
        {"id": "name", "label": "Same patient on every document", "status": "fail" if any(f.get("check_id") == "name_age_mismatch" and (f.get("compared_values") or {}).get("field") == "patient_name" for f in view.flags) else "pass", "detail": str(view.fields.get("patient_name") or "Not extracted")},
        {"id": "age", "label": "Age consistent", "status": "fail" if any(f.get("check_id") == "name_age_mismatch" and (f.get("compared_values") or {}).get("field") == "age" for f in view.flags) else "pass", "detail": str(view.ctx.get("member_age") or "Not available")},
        {"id": "dates", "label": "Dates plausible", "status": "fail" if "impossible_dates" in flag_ids else ("pass" if adm and dis else "pending"), "detail": f"{adm or '?'} to {dis or '?'}"},
        {"id": "arithmetic", "label": "Bill arithmetic", "status": "fail" if "total_mismatch" in flag_ids else "pass", "detail": "Stated total matches line sum" if "total_mismatch" not in flag_ids else "Total mismatch detected"},
        {"id": "duplicates", "label": "Duplicate bills", "status": "fail" if "duplicate_bill" in flag_ids else "pass", "detail": "No duplicate bills" if "duplicate_bill" not in flag_ids else "Duplicate bill detected"},
        {"id": "tampering", "label": "Alteration / scan quality", "status": "warn" if "possible_tampering" in flag_ids else "pass", "detail": "Review flagged lines" if "possible_tampering" in flag_ids else "Clean scan"},
        {"id": "policy_no", "label": "Policy number vs. card", "status": "pass" if pol_ok else "fail", "detail": view.policy_number},
        {"id": "plan", "label": "Plan identified", "status": "pass" if plan_ok else "warn", "detail": str(view.ctx.get("plan_name") or "Unmapped")},
        {"id": "core", "label": "Core policy record", "status": "pass" if (core_p and core_p.get("lookup_status") == "found") else "pending", "detail": "Synced from core" if (core_p and core_p.get("lookup_status") == "found") else "Pending / not synced"},
        {"id": "waiting", "label": "Waiting periods", "status": "pending" if wp_pending else "pass", "detail": "Policy start date needed" if wp_pending else "Checked"},
    ]


def _build_issues(view: ClaimView) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for f in view.flags:
        cid = f.get("check_id")
        if cid == "duplicate_bill":
            issues.append({
                "code": "duplicate_bill",
                "officer": str(f.get("summary") or "Duplicate bill detected."),
                "claimant_en": "Please confirm whether the repeated bill pages refer to the same hospitalisation.",
                "claimant_hi": "कृपया पुष्टि करें कि बार-बार लगाए गए बिल पृष्ठ एक ही भर्ती से संबंधित हैं।",
                "next_step": "Confirm the repeated pages are the same bill (not two stays) before approving.",
            })
        elif cid == "total_mismatch":
            issues.append({
                "code": "total_mismatch",
                "officer": str(f.get("summary") or "Stated bill total differs from line items."),
                "claimant_en": "Please provide a revised itemised hospital bill where the total matches the line items.",
                "claimant_hi": "कृपया संशोधित विस्तृत अस्पताल बिल प्रदान करें जिसमें कुल राशि सभी मदों के योग से मेल खाती हो।",
                "next_step": "Request a corrected itemised bill from the hospital.",
            })
        elif cid == "name_age_mismatch":
            issues.append({
                "code": "name_age_mismatch",
                "officer": str(f.get("summary") or "Patient name or age differs across documents."),
                "claimant_en": "Please share a government ID or hospital correction letter confirming the patient's name and age.",
                "claimant_hi": "कृपया रोगी के नाम और आयु की पुष्टि के लिए पहचान पत्र या अस्पताल का सुधार पत्र साझा करें।",
                "next_step": "Verify patient identity against the policy card.",
            })
        elif cid == "impossible_dates":
            issues.append({
                "code": "impossible_dates",
                "officer": str(f.get("summary") or "Hospitalisation dates appear inconsistent."),
                "claimant_en": "Please submit a corrected discharge summary confirming the admission and discharge dates.",
                "claimant_hi": "कृपया भर्ती और छुट्टी की सही तिथियों की पुष्टि करने वाला संशोधित डिस्चार्ज सारांश जमा करें।",
                "next_step": "Verify admission, discharge, and bill dates.",
            })
        elif cid == "possible_tampering":
            issues.append({
                "code": "possible_tampering",
                "officer": str(f.get("summary") or "Low-confidence or inferred amount detected."),
                "claimant_en": "Please provide a clearer scan or photo of the hospital bill.",
                "claimant_hi": "कृपया अस्पताल के बिल की स्पष्ट स्कैन कॉपी या फोटो प्रदान करें।",
                "next_step": "Inspect the flagged line amount against the original document image.",
            })
    for r in view.reason_codes:
        if r.startswith("POLICY_CONTEXT_UNAVAILABLE:waiting_period"):
            issues.append({
                "code": r,
                "officer": "Policy start date is not available on the card or core cache; waiting period cannot be verified.",
                "claimant_en": "We are verifying your policy start date to complete the waiting-period check.",
                "claimant_hi": "प्रतीक्षा अवधि की जांच पूरी करने के लिए हम आपकी पॉलिसी की प्रारंभ तिथि सत्यापित कर रहे हैं।",
                "next_step": "Sync the policy start date from core before approving.",
            })
    return issues


def _build_notice(view: ClaimView, issues: list[dict[str, str]], deds: dict[str, Decimal]) -> dict[str, dict[str, Any]]:
    patient = view.fields.get("patient_name") or "Policyholder"
    pol = view.policy_number
    dec = view.decision
    pay_s = inr(view.payable)
    bill_s = inr(view.billed)
    ded_list_en = [f"{k.replace('_', ' ').title()}: {inr(v)}" for k, v in deds.items()]
    ded_list_hi = [f"{k.replace('_', ' ').title()}: {inr(v)}" for k, v in deds.items()]
    req_en = [i["claimant_en"] for i in issues]
    req_hi = [i["claimant_hi"] for i in issues]

    if dec == "approve":
        subj_en = f"Claim {view.claim_id} — Approved for {pay_s}"
        p_en = [f"Your claim under policy {pol} has been reviewed and is recommended for approval of {pay_s}."]
        subj_hi = f"दावा {view.claim_id} — {pay_s} के लिए स्वीकृत"
        p_hi = [f"पॉलिसी {pol} के अंतर्गत आपके दावे की समीक्षा की गई है और {pay_s} की स्वीकृति की अनुशंसा की गई है।"]
    elif dec == "reject":
        subj_en = f"Claim {view.claim_id} — Not Payable"
        p_en = [f"After reviewing claim {view.claim_id} under policy {pol}, no amount is payable under the applicable policy terms."]
        subj_hi = f"दावा {view.claim_id} — देय नहीं"
        p_hi = [f"पॉलिसी {pol} के अंतर्गत दावा {view.claim_id} की समीक्षा के बाद लागू नियमों के अनुसार कोई राशि देय नहीं है।"]
    elif dec == "partial":
        diff = (view.billed - view.payable) if (view.billed is not None and view.payable is not None) else None
        subj_en = f"Claim {view.claim_id} — Partially Approved for {pay_s}"
        p_en = [f"Your claim for {bill_s} under policy {pol} is recommended for partial approval of {pay_s} (deduction of {inr(diff)})."]
        subj_hi = f"दावा {view.claim_id} — {pay_s} के लिए आंशिक रूप से स्वीकृत"
        p_hi = [f"पॉलिसी {pol} के अंतर्गत {bill_s} के आपके दावे पर {pay_s} की आंशिक स्वीकृति ({inr(diff)} की कटौती) की अनुशंसा की गई है।"]
    else:
        subj_en = f"Claim {view.claim_id} — Additional Information Required"
        p_en = [f"Your claim under policy {pol} has an eligible calculated amount of {pay_s}, held pending the clarification(s) listed below."]
        subj_hi = f"दावा {view.claim_id} — अतिरिक्त जानकारी आवश्यक"
        p_hi = [f"पॉलिसी {pol} के अंतर्गत आपके दावे की पात्र राशि {pay_s} है, जो नीचे दिए गए स्पष्टीकरणों तक रोकी गई है।"]

    return {
        "en": {
            "subject": subj_en,
            "greeting": f"Dear {patient},",
            "paragraphs": p_en,
            "deductions": ded_list_en,
            "requests": req_en,
            "closing": "Draft for officer review. Please contact us if you have any questions.",
        },
        "hi": {
            "subject": subj_hi,
            "greeting": f"प्रिय {patient},",
            "paragraphs": p_hi,
            "deductions": ded_list_hi,
            "requests": req_hi,
            "closing": "अधिकारी की समीक्षा के लिए ड्राफ्ट। किसी भी प्रश्न के लिए कृपया हमसे संपर्क करें।",
        },
    }


def build_narrative(claim_id: str, policy_number: str, result: dict[str, Any], details: dict[str, Any]) -> dict[str, Any]:
    view = ClaimView(claim_id, policy_number, result, details)
    deds = deductions(view)
    checks = _build_checks(view)
    issues = _build_issues(view)
    notice = _build_notice(view, issues, deds)

    patient = view.fields.get("patient_name") or "Patient"
    age = view.ctx.get("member_age")
    age_s = f", {age}" if age is not None else ""
    plan_s = view.ctx.get("plan_name") or "Unmapped plan"
    si_s = inr(view.ctx.get("sum_insured"))
    hosp = view.ctx.get("hospital") or "the hospital"
    adm = view.fields.get("admission_date") or "unknown date"
    dis = view.fields.get("discharge_date") or "unknown date"
    nights = _nights(adm, dis)
    nights_s = f" ({nights} nights)" if nights is not None else ""
    dx = view.fields.get("diagnosis") or "unspecified condition"
    proc = view.ctx.get("procedure") or "Medical management"

    p1 = f"{patient}{age_s}, holding policy {policy_number} ({plan_s}, sum insured {si_s}), was admitted to {hosp} on {adm} and discharged on {dis}{nights_s} for {dx}; procedure: {proc}."
    ded_parts = [f"{inr(v)} for {k.replace('_', ' ')}" for k, v in deds.items()]
    ded_clause = f", after deducting {', '.join(ded_parts)}" if ded_parts else ""
    p2 = f"The hospital billed {inr(view.billed)} across {len(view.details.get('lines') or [])} line items. The policy rules allow {inr(view.payable)}{ded_clause}."
    passed = sum(1 for c in checks if c["status"] == "pass")
    open_n = len(issues)
    p3 = f"Verification: {passed} checks passed and {open_n} item(s) need an officer." + (
        f" {issues[0]['officer']}" if issues else ""
    )
    if view.decision == "query":
        p4 = f"Recommendation: Clarification needed. The calculated payable of {inr(view.payable)} is held until the items above are resolved."
    elif view.decision == "partial":
        p4 = f"Recommendation: Partial approval of {inr(view.payable)} against {inr(view.billed)} billed."
    elif view.decision == "approve":
        p4 = f"Recommendation: Approve {inr(view.payable)} in full."
    else:
        p4 = "Recommendation: Reject under applicable policy terms."

    executive = {
        "paragraphs": [p1, p2, p3, p4],
        "next_steps": [i["next_step"] for i in issues] or ["Review the calculation and confirm the recommendation."],
    }

    docs = []
    for f in view.details.get("files") or []:
        docs.append({
            "filename": f.get("filename"),
            "classification": f.get("classification"),
            "page_count": f.get("page_count", 1),
            "engine": f.get("engine") or "Local OCR",
            "mean_confidence": f.get("mean_confidence"),
            "low_lines": f.get("low_lines") or [],
        })

    return {
        "generation_source": "python_template",
        "executive": executive,
        "checks": checks,
        "issues": issues,
        "documents": docs,
        "sources_summary": f"{len(docs)} document(s) processed on this server.",
        "lines": view.details.get("lines") or [],
        "policy": {
            "plan": view.policy.get("plan"),
            "plan_name": view.policy.get("plan_name"),
            "version": view.policy.get("version"),
            "sha256": view.policy.get("sha256"),
            "citations": view.policy.get("citations") or [],
        },
        "notice": notice,
        "deductions": {k: str(v) for k, v in deds.items()},
    }
