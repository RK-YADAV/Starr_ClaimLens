from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from copilot.models import BillLine, ClaimFacts, Evidence, FieldValue

CENT = Decimal("0.01")

_KNOWN_LABELS = (
    "Patient Name",
    "Patient",
    "Member Name",
    "Member",
    "Policy No",
    "Policy Number",
    "Plan Name",
    "Plan",
    "DOB",
    "Date of Birth",
    "Sum Insured",
    "Admission Date",
    "Date of Admission",
    "DOA",
    "Discharge Date",
    "Date of Discharge",
    "DOD",
    "Diagnosis",
    "Procedure",
    "History",
    "Hospital",
    "Bill No",
    "Bill Number",
    "Bill Date",
    "Invoice No",
    "Collected",
    "Reported",
    "Age",
    "Sex",
    "Gender",
    "Room Type",
    "Room",
    "GSTIN",
    "Admitted", "Discharged", "Age / Sex", "Name", "IP No", "Treating doctor",
)

def _label_pattern(label: str) -> str:
    return r"\s*".join(re.escape(word) for word in label.split())

_LABEL_ALT = "|".join(_label_pattern(label) for label in sorted(_KNOWN_LABELS, key=len, reverse=True))

_GLUED_LABEL_RE = re.compile(
    r"(?<!^)(?<!\s)(" + _LABEL_ALT + r")\s*[:;]",
    re.IGNORECASE,
)


@dataclass
class Token:
    text: str
    bbox: list[float] | None = None
    cy: float = 0.0
    cx: float = 0.0
    confidence: float | None = None
    row: int = 0
    line: int = 0

    @property
    def height(self) -> float:
        if self.bbox and len(self.bbox) == 4:
            return max(0.001, float(self.bbox[3]) - float(self.bbox[1]))
        return 0.02


@dataclass
class PageData:
    file_id: str
    filename: str
    sha256: str
    page: int
    text: str
    tokens: list[Token] = field(default_factory=list)
    page_type: str = "other"


def pages_from_documents(documents: list[dict[str, Any]]) -> list[PageData]:
    out: list[PageData] = []
    for doc in documents:
        fid = str(doc.get("file_id") or doc.get("filename") or "")
        fname = str(doc.get("filename") or fid)
        sha = str(doc.get("sha256") or "")
        provs = doc.get("page_provenance") or []
        for idx, (page_no, text) in enumerate(doc.get("pages") or []):
            p_prov = provs[idx] if idx < len(provs) else []
            tokens: list[Token] = []
            for item in p_prov:
                if not isinstance(item, dict):
                    continue
                t_text = str(item.get("text") or "").strip()
                if not t_text:
                    continue
                bbox = item.get("bbox")
                center = item.get("center")
                if isinstance(center, (list, tuple)) and len(center) == 2:
                    cx, cy = float(center[0]), float(center[1])
                elif isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    cx = (float(bbox[0]) + float(bbox[2])) / 2.0
                    cy = (float(bbox[1]) + float(bbox[3])) / 2.0
                else:
                    cx, cy = 0.0, 0.0
                conf = item.get("confidence")
                tokens.append(
                    Token(
                        text=t_text,
                        bbox=[float(x) for x in bbox] if bbox and len(bbox) == 4 else None,
                        cy=cy,
                        cx=cx,
                        confidence=float(conf) if conf is not None else None,
                        row=int(item.get("row") or 0),
                        line=int(item.get("line") or 0),
                    )
                )
            p = PageData(
                file_id=fid,
                filename=fname,
                sha256=sha,
                page=int(page_no),
                text=str(text or ""),
                tokens=tokens,
            )
            p.page_type = classify_page(p.text)
            out.append(p)
    return out


def classify_page(text: str) -> str:
    low = (text or "").casefold()
    if re.search(r"policy\s*(?:no|number)\b.*?sum\s*insured", low, re.IGNORECASE | re.DOTALL) or re.search(r"policy\s*card|member\s*:.*dob\s*:", low):
        return "policy_card"
    if re.search(r"discharge\s*summary|date\s*of\s*admission|date\s*of\s*discharge|final\s*diagnosis", low):
        return "discharge"
    if re.search(r"lab\s*report|laboratory|collected\s*:|reference\s*range|hemoglobin|platelet", low):
        return "lab_report"
    if re.search(r"\b(?:prescription|rx|tablet|capsule|mg|tds|bd|od)\b", low):
        if not re.search(r"particulars|grand\s*total", low): return "prescription"
    if re.search(r"bill\s*no|invoice|particulars|grand\s*total|total\s*billed|amount", low):
        return "bill"
    if re.search(r"member\s*id|identity|date\s*of\s*birth|aadhaar|patient\s*id", low):
        return "id"
    return "other"


def _normalise_line(line: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", line) if not unicodedata.combining(c)).replace(";", ":")
    s = _GLUED_LABEL_RE.sub(r" \1:", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_money(raw: str | Decimal | int | None) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw.quantize(CENT, rounding=ROUND_HALF_UP) if raw.is_finite() else None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("₹", "").replace("Rs.", "").replace("Rs", "").replace("INR", "").strip()
    # Fix OCR comma decimals like "15,000,00" -> "15000.00"
    m = re.match(r"^(\d[\d,]*),(\d{2})$", s)
    if m:
        s = m.group(1).replace(",", "") + "." + m.group(2)
    else:
        s = s.replace(",", "")
    s = s.replace(" ", "")
    try:
        val = Decimal(s)
        if not val.is_finite() or val < 0:
            return None
        return val.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_date(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})\b", s)
    if m:
        mo = _MONTHS.get(m.group(2).casefold()[:3])
        if mo:
            try:
                return date(int(m.group(3)), mo, int(m.group(1))).isoformat()
            except ValueError:
                return None
    return None


def clean_name(raw: str | None) -> str | None:
    if not raw:
        return None
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(raw))
    s = re.sub(r"\blyer\b", "Iyer", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" :;-|,.")
    s = re.sub(r"\b(age|sex|gender|dob|collected|policy)\b.*$", "", s, flags=re.IGNORECASE).strip()
    if not s or len(s) < 2:
        return None
    return s


def _fold_name_key(name: str | None) -> str:
    if not name:
        return ""
    s = name.casefold()
    s = s.replace("rn", "m").replace("0", "o").replace("1", "l").replace("i", "l")
    return re.sub(r"[^a-z]", "", s)


def clean_diagnosis(raw: str | None) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    s = re.sub(r"\s+", " ", str(raw)).strip(" :;-|,.")
    # OCR commonly renders the leading J in ICD-10 J18.9 as "()".
    if re.search(r"pneumonia", s, re.IGNORECASE):
        s = re.sub(r"\(\s*\)\s*(18\.9)\s*\)?", r"J\1", s, flags=re.IGNORECASE)
    code = None
    m = re.search(r"\b([A-Z]\d{2}(?:\.\d{1,2})?)\b", s)
    if m:
        code = m.group(1)
        s = re.sub(r"\(?\s*" + re.escape(code) + r"\s*\)?", "", s).strip(" -:;,.()")
    return (s or None), code


def categorise(description: str) -> str:
    low = description.casefold()
    if any(k in low for k in ("diet", "attendant", "toiletries", "admission kit", "documentation", "gloves", "telephone", "cosmetic")):
        return "non_payable"
    if "icu" in low:
        return "icu"
    if any(k in low for k in ("room", "bed", "ward")):
        return "room"
    if "nursing" in low:
        return "nursing"
    if any(k in low for k in ("surgeon", "surgery", "operation")):
        return "surgeon"
    if "anaesth" in low or "anesth" in low:
        return "anaesthetist"
    if re.search(r"\bot\b", low) or "operation theatre" in low:
        return "ot"
    if any(k in low for k in ("doctor", "consult", "visit", "physician")):
        return "doctor_visit"
    if any(k in low for k in ("cataract", "phaco", "iol", "lens")):
        return "cataract"
    if any(k in low for k in ("pharmacy", "medicine", "drug", "injection", "tablet")):
        return "pharmacy"
    if any(k in low for k in ("implant", "stent", "prosthesis")):
        return "implant"
    if any(k in low for k in ("consumable", "syringe", "dressing", "bandage")):
        return "consumables"
    if any(k in low for k in ("lab", "diagnostic", "x-ray", "xray", "mri", "ct scan", "blood test", "pathology")):
        return "diagnostics"
    return "other"


def parse_room(lines: list[BillLine], admission_date: str | None = None, discharge_date: str | None = None) -> tuple[str | None, Decimal | None, int | None]:
    room_candidates = [ln for ln in lines if ln.category in {"room", "icu"}]
    room_candidates.sort(key=lambda ln: ln.category == "icu")
    for ln in room_candidates:
        if ln.category in {"room", "icu"}:
            m = re.search(r"(\d+)\s*(?:days?|nights?)", ln.description, re.IGNORECASE)
            if not m:
                m = re.search(r"(?:x|×)\s*(\d+)\b", ln.description, re.IGNORECASE)
            days = int(m.group(1)) if m else None
            stated = re.search(r"(?:@|at)?\s*(?:Rs\.?|INR|â‚¹)\s*([\d,]+(?:\.\d{1,2})?)\s*(?:/\s*day|per\s+day)", ln.description, re.I)
            if stated:
                rate = parse_money(stated.group(1))
            elif days and days > 0 and ln.amount is not None:
                rate = (ln.amount / Decimal(days)).quantize(CENT, rounding=ROUND_HALF_UP)
            elif admission_date and discharge_date and ln.amount is not None:
                try:
                    days = max(1, (date.fromisoformat(discharge_date) - date.fromisoformat(admission_date)).days)
                    rate = (ln.amount / Decimal(days)).quantize(CENT, rounding=ROUND_HALF_UP)
                except ValueError:
                    rate = None
            else:
                rate = None
            return ln.category, rate, days
    return None, None, None


def age_on(dob_iso: str | None, ref_iso: str | None) -> int | None:
    if not dob_iso or not ref_iso:
        return None
    try:
        dob = date.fromisoformat(dob_iso)
        ref = date.fromisoformat(ref_iso)
    except ValueError:
        return None
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def _extract_label_values(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    lines = [_normalise_line(r) for r in text.splitlines()]
    lines = [l for l in lines if l]
    for i, norm in enumerate(lines):
        norm_fixed = re.sub(r"\bsuminsured\b", "Sum Insured", norm, flags=re.IGNORECASE)
        for label in sorted(_KNOWN_LABELS, key=len, reverse=True):
            m = re.search(r"\b" + _label_pattern(label) + r"\s*:\s*(?:\|\s*)?(.*?)(?=\s*\b(?:" + _LABEL_ALT + r")\s*:|$)", norm_fixed, re.IGNORECASE)
            if m:
                key = label.casefold().replace(" ", "_")
                val = m.group(1).strip(" |\t")
                if val and key not in out:
                    out[key] = val
                continue
    # Direct fallback for printed Starr plan names anywhere on the card
    if "plan" not in out and "plan_name" not in out:
        m_plan = re.search(r"\b(Starr\s+(?:Smart\s+Health|Family\s+Floater|Senior\s+Care))\b", text, re.IGNORECASE)
        if m_plan:
            out["plan_name"] = m_plan.group(1).strip()
    return out


def _parse_geometric_bill_rows(
    page: PageData,
) -> tuple[list[BillLine], Decimal | None, list[str]]:
    amount_pattern = re.compile(r"^(?:₹|Rs\.?|INR)?\s*(\d[\d,]*(?:[.,]\d{2})?)$", re.IGNORECASE)
    amount_cells: list[tuple[Token, Decimal, list[float]]] = []
    header_rows = {t.row for t in page.tokens if t.row and re.search(r"\b(particulars|description)\b", t.text, re.I)}
    amount_header_rows = {t.row for t in page.tokens if t.row and re.search(r"\bamount\b", t.text, re.I)}
    header_row = min((r for r in header_rows if any(abs(r-a) <= 1 for a in amount_header_rows)), default=None)
    total_rows = [t.row for t in page.tokens if t.row and re.search(r"\btotal\b", t.text, re.I)]
    first_total_row = min(total_rows, default=None)
    for token in page.tokens:
        bbox = token.bbox
        if not bbox or len(bbox) != 4 or bbox[0] < 0.55:
            continue
        if header_row is not None and token.row <= header_row:
            continue
        if first_total_row is not None and token.row > first_total_row:
            continue
        match = amount_pattern.fullmatch(token.text.strip())
        amount = parse_money(match.group(1)) if match else None
        if amount is not None:
            amount_cells.append((token, amount, bbox))

    if len(amount_cells) < 2:
        return [], None, []

    descriptions = [
        (index, token, token.bbox)
        for index, token in enumerate(page.tokens)
        if token.bbox
        and len(token.bbox) == 4
        and token.bbox[2] <= 0.65
        and token.text.strip()
        and not amount_pattern.fullmatch(token.text.strip())
    ]
    room_rate_context = next(
        (
            token.text.strip()
            for token in page.tokens
            if token.bbox
            and len(token.bbox) == 4
            and token.bbox[2] <= 0.65
            and re.search(r"\b(room|icu|bed|ward)\b", token.text, re.IGNORECASE)
            and re.search(r"(?:/|per\s+)day\b", token.text, re.IGNORECASE)
            and re.search(r"(?:x|×)\s*\d+\b", token.text, re.IGNORECASE)
        ),
        None,
    )
    used_descriptions: set[int] = set()
    lines: list[BillLine] = []
    stated_total: Decimal | None = None
    quality_signals: list[str] = []

    for amount_token, amount, amount_bbox in amount_cells:
        amount_y = (amount_bbox[1] + amount_bbox[3]) / 2
        matches = [
            (
                abs(amount_y - (bbox[1] + bbox[3]) / 2),
                index,
                token,
                bbox,
            )
            for index, token, bbox in descriptions
            if index not in used_descriptions
            and bbox[2] <= amount_bbox[0] + 0.02
            and (token.row == amount_token.row if token.row and amount_token.row
                 else abs(amount_y - (bbox[1] + bbox[3]) / 2) <= 0.015)
        ]
        if not matches:
            continue
        _, description_index, description_token, description_bbox = min(
            matches, key=lambda item: item[0]
        )
        used_descriptions.add(description_index)
        description = description_token.text.strip()
        if re.search(
            r"\b(grand\s+total|net\s+total|bill\s+total|total(?:\s+amount|\s+billed)?|amount\s+payable)\b",
            description,
            re.IGNORECASE,
        ):
            stated_total = amount
            continue
        if description.casefold() in {
            "particulars",
            "description",
            "amount",
            "qty",
            "quantity",
            "rate",
            "unit price",
        }:
            continue
        if (
            room_rate_context
            and categorise(description) in {"room", "icu"}
            and room_rate_context.casefold() not in description.casefold()
        ):
            description = f"{description} {room_rate_context}"

        confidence_values = [
            value
            for value in (description_token.confidence, amount_token.confidence)
            if value is not None
        ]
        confidence = min(confidence_values) if confidence_values else None
        if confidence is not None and confidence < 0.9:
            quality_signals.append(f"low_conf:{description}:{confidence}")
        evidence_bbox = [
            min(description_bbox[0], amount_bbox[0]),
            min(description_bbox[1], amount_bbox[1]),
            max(description_bbox[2], amount_bbox[2]),
            max(description_bbox[3], amount_bbox[3]),
        ]
        lines.append(
            BillLine(
                description=description,
                amount=amount,
                category=categorise(description),
                evidence=Evidence(
                    file_id=page.file_id,
                    page=page.page,
                    excerpt=f"{description} {amount_token.text.strip()}",
                    bbox=evidence_bbox,
                    line=description_token.line or None,
                ),
                confidence=confidence,
                review_required=(confidence is None or confidence < 0.9),
            )
        )

    return lines, stated_total, quality_signals


def parse_bill(page: PageData) -> dict[str, Any]:
    """Parse bill lines and total from a bill page using text fallback and optional geometry."""
    lines: list[BillLine] = []
    stated_total: Decimal | None = None
    bill_no: str | None = None
    bill_date: str | None = None
    hospital: str | None = None
    flags: list[str] = []
    quality_signals: list[str] = []

    kv = _extract_label_values(page.text)
    bill_no = kv.get("bill_no") or kv.get("bill_number") or kv.get("invoice_no")
    bill_date = parse_date(kv.get("bill_date"))
    hospital = kv.get("hospital")

    raw_lines = [l.strip() for l in page.text.splitlines() if l.strip()]
    if not hospital and raw_lines:
        first = raw_lines[0]
        if len(first) > 3 and not re.search(r"bill|invoice|particulars|date|patient", first, re.IGNORECASE):
            hospital = first

    for idx, raw in enumerate(raw_lines, start=1):
        norm = _normalise_line(raw)
        low = norm.casefold()
        if any(k in low for k in ("grand total", "total billed", "net total", "total amount")) or re.match(r"^total\b", low):
            m_amt = re.findall(r"(?:₹|Rs\.?|INR)?\s*(\d[\d,]*(?:[.,]\d{2})?)", norm)
            if m_amt:
                parsed = parse_money(m_amt[-1])
                if parsed is not None:
                    stated_total = parsed
            continue
        if any(k in low for k in ("particulars", "description", "bill no", "invoice", "patient", "policy", "gstin", "date")):
            continue
        m_row = re.match(r"^(.+?)\s+(?:₹|Rs\.?|INR)?\s*(\d[\d,]*(?:[.,]\d{2})?)\s*$", norm)
        if m_row:
            desc = m_row.group(1).strip(" -|.")
            amt = parse_money(m_row.group(2))
            if desc and amt is not None:
                conf = None
                bbox = None
                if idx - 1 < len(page.tokens):
                    conf = page.tokens[idx - 1].confidence
                    bbox = page.tokens[idx - 1].bbox
                if conf is not None and conf < 0.9:
                    quality_signals.append(f"low_conf:{desc}:{conf}")
                lines.append(
                    BillLine(
                        description=desc,
                        amount=amt,
                        category=categorise(desc),
                        evidence=Evidence(file_id=page.file_id, page=page.page, excerpt=norm, bbox=bbox, line=idx),
                        confidence=conf,
                        review_required=(conf is None or conf < 0.9),
                    )
                )

    geometric_lines, geometric_total, geometric_quality = _parse_geometric_bill_rows(page)
    if geometric_lines:
        lines = geometric_lines
        if geometric_total is not None:
            stated_total = geometric_total
        quality_signals = geometric_quality

    line_sum = sum((l.amount for l in lines if l.amount is not None), Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)
    if stated_total is not None and lines and abs(stated_total - line_sum) > Decimal("1.00"):
        flags.append("total_mismatch")

    return {
        "file_id": page.file_id,
        "filename": page.filename,
        "page": page.page,
        "bill_no": bill_no,
        "bill_date": bill_date,
        "hospital": hospital,
        "lines": lines,
        "stated_total": stated_total,
        "line_sum": line_sum,
        "flags": flags,
        "quality_signals": quality_signals,
        "unreadable_lines": [l.description for l in lines if l.amount is None],
    }


def extract_claim(
    documents: list[dict[str, Any]],
    hashes: list[str] | None = None,
) -> tuple[ClaimFacts, dict[str, Any], list[str]]:
    pages = pages_from_documents(documents)
    priority = {"discharge": 0, "bill": 1, "policy_card": 2, "lab_report": 3, "prescription": 4, "other": 5}
    pages_sorted = sorted(pages, key=lambda p: priority.get(p.page_type, 5))

    patient_name: str | None = None
    patient_src: Evidence | None = None
    admission_date: str | None = None
    admission_src: Evidence | None = None
    discharge_date: str | None = None
    discharge_src: Evidence | None = None
    diagnosis: str | None = None
    diagnosis_code: str | None = None
    diagnosis_src: Evidence | None = None
    plan_name: str | None = None
    member_dob: str | None = None
    sum_insured: Decimal | None = None
    member_name: str | None = None
    card_policy_number: str | None = None
    history: str | None = None
    procedure: str | None = None
    hospital: str | None = None

    seen_names: list[tuple[str, str]] = []
    seen_ages: list[tuple[str, int]] = []

    for p in pages_sorted:
        kv = _extract_label_values(p.text)
        ev = Evidence(file_id=p.file_id, page=p.page, excerpt=None, bbox=None, line=None)
        nm = clean_name(kv.get("patient_name") or kv.get("patient") or kv.get("member_name") or kv.get("member") or kv.get("name"))
        if nm:
            seen_names.append((p.filename, nm))
            if patient_name is None:
                patient_name, patient_src = nm, ev
        if kv.get("age") or kv.get("age_/_sex"):
            m_age = re.search(r"(\d{1,3})", kv.get("age") or kv.get("age_/_sex", ""))
            if m_age:
                seen_ages.append((p.filename, int(m_age.group(1))))
        if admission_date is None:
            ad = parse_date(kv.get("admission_date") or kv.get("date_of_admission") or kv.get("doa") or kv.get("admitted"))
            if ad:
                admission_date, admission_src = ad, ev
        if discharge_date is None:
            dd = parse_date(kv.get("discharge_date") or kv.get("date_of_discharge") or kv.get("dod") or kv.get("discharged"))
            if dd:
                discharge_date, discharge_src = dd, ev
        if diagnosis is None and kv.get("diagnosis"):
            dx, code = clean_diagnosis(kv.get("diagnosis"))
            if dx:
                diagnosis, diagnosis_code, diagnosis_src = dx, code, ev
        if p.page_type == "policy_card":
            plan_name = plan_name or kv.get("plan_name") or kv.get("plan")
            member_dob = member_dob or parse_date(kv.get("dob") or kv.get("date_of_birth"))
            sum_insured = sum_insured or parse_money(kv.get("sum_insured"))
            member_name = member_name or nm
            card_policy_number = card_policy_number or kv.get("policy_no") or kv.get("policy_number")
        if history is None and kv.get("history"):
            history = kv.get("history")
        if procedure is None and kv.get("procedure"):
            procedure = kv.get("procedure")
        if hospital is None and kv.get("hospital"):
            hospital = kv.get("hospital")

    # Parse bills & deduplicate within claim
    bills: list[dict[str, Any]] = []
    seen_bill_keys: dict[str, str] = {}
    seen_bill_contents: dict[str, str] = {}
    dup_bills_within: list[str] = []
    duplicate_bill_conflicts: list[str] = []
    all_lines: list[BillLine] = []
    total_checks: list[dict[str, Any]] = []
    quality_signals: list[str] = []
    for p in pages:
        if p.page_type != "bill":
            continue
        b = parse_bill(p)
        bill_no = re.sub(r"[^a-z0-9]", "", (b.get("bill_no") or "").casefold())
        content_parts = sorted(
            (re.sub(r"\s+", " ", line.description).casefold(), str(line.amount), line.category)
            for line in b["lines"]
        )
        content_key = json.dumps(
            {"lines": content_parts, "stated_total": str(b.get("stated_total"))},
            sort_keys=True,
        )
        prior_by_number = seen_bill_keys.get(bill_no) if bill_no else None
        if content_key in seen_bill_contents:
            dup_bills_within.append(b.get("bill_no") or p.filename)
            continue
        if prior_by_number is not None:
            duplicate_bill_conflicts.append(b.get("bill_no") or p.filename)
        if bill_no:
            seen_bill_keys[bill_no] = content_key
        seen_bill_contents[content_key] = bill_no
        bills.append(b)
        if hospital is None and b.get("hospital"):
            hospital = b["hospital"]
        all_lines.extend(b["lines"])
        quality_signals.extend(b["quality_signals"])
        if b["stated_total"] is not None:
            mismatch = abs(b["stated_total"] - b["line_sum"]) > Decimal("1.00")
            total_checks.append(
                {
                    "file": p.filename,
                    "bill_no": b["bill_no"],
                    "stated_total": str(b["stated_total"]),
                    "line_sum": str(b["line_sum"]),
                    "mismatch": mismatch,
                }
            )

    total_billed = sum((l.amount for l in all_lines if l.amount is not None), Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP) if any(l.amount is not None for l in all_lines) else None
    if total_billed is None and bills:
        stated = [b["stated_total"] for b in bills if b["stated_total"] is not None]
        if stated:
            total_billed = sum(stated, Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)

    cross_findings: list[dict[str, Any]] = []
    name_keys = {_fold_name_key(n): (f, n) for f, n in seen_names if _fold_name_key(n)}
    if len(name_keys) > 1:
        cross_findings.append({"kind": "patient_name", "compared_values": [n for _, n in name_keys.values()]})
    unique_ages = sorted({a for _, a in seen_ages})
    if len(unique_ages) > 1 and (max(unique_ages) - min(unique_ages)) > 1:
        cross_findings.append({"kind": "age", "compared_values": [str(a) for a in unique_ages]})

    accident = bool(history and re.search(r"road\s*traffic\s*accident|rta|accident|trauma|injury", history, re.IGNORECASE))
    room_type, room_rate, room_days = parse_room(all_lines, admission_date, discharge_date)
    room_rate_source = "stated" if room_rate is not None and any(re.search(r"(?:@|at)?\s*(?:Rs\.?|INR|â‚¹).*?(?:/\s*day|per\s+day)", l.description, re.I) for l in all_lines if l.category in {"room", "icu"}) else ("amount_over_days" if room_days else ("dates" if room_rate is not None else None))
    room_rates_by_line: dict[str, str] = {}
    room_rate_conflicts: list[str] = []
    date_nights = None
    if admission_date and discharge_date:
        try: date_nights = max(1, (date.fromisoformat(discharge_date) - date.fromisoformat(admission_date)).days)
        except ValueError: date_nights = None
    for room_line in all_lines:
        if room_line.category not in {"room", "icu"} or room_line.amount is None: continue
        stated_match = re.search(r"(?:@|at)?\s*(?:Rs\.?|INR|â‚¹)\s*([\d,]+(?:\.\d{1,2})?)\s*(?:/\s*day|per\s+day)", room_line.description, re.I)
        days_match = re.search(r"(?:x|Ã—)\s*(\d+)\b|(\d+)\s*(?:days?|nights?)\b", room_line.description, re.I)
        line_days = int(next(g for g in days_match.groups() if g)) if days_match else date_nights
        derived = (room_line.amount / Decimal(line_days)).quantize(CENT, rounding=ROUND_HALF_UP) if line_days else None
        stated_rate = parse_money(stated_match.group(1)) if stated_match else None
        if stated_rate is not None and derived is not None and abs(stated_rate - derived) > Decimal("1.00"):
            room_rate_conflicts.append(room_line.description)
        rate_value = stated_rate or derived
        if rate_value is not None: room_rates_by_line[room_line.description] = str(rate_value)
    if room_rate_conflicts:
        quality_signals.extend(f"room_rate_conflict:{desc}" for desc in room_rate_conflicts)
    if room_rate is None:
        for page in pages:
            header_rate = re.search(r"\broom\s*:\s*(?:@\s*)?(?:Rs\.?|INR|â‚¹)\s*([\d,]+(?:\.\d{1,2})?)\s*(?:/\s*day|per\s+day)", page.text, re.I)
            if header_rate:
                room_rate = parse_money(header_rate.group(1))
                room_rate_source = "stated"
                room_type = room_type or "room"
                break
    member_age = age_on(member_dob, admission_date) or (seen_ages[0][1] if seen_ages else None)

    policy_context = {
        "plan_name": plan_name,
        "member_dob": member_dob,
        "sum_insured": str(sum_insured) if sum_insured is not None else None,
        "member_name": member_name,
        "card_policy_number": card_policy_number,
        "member_age": member_age,
        "room_type": room_type,
        "room_rate_per_day": str(room_rate) if room_rate is not None else None,
        "room_days": room_days,
        "room_rate_source": room_rate_source,
        "room_rates_by_line": room_rates_by_line,
        "room_rate_conflicts": room_rate_conflicts,
        "history": history,
        "accident": accident,
        "procedure": procedure,
        "diagnosis_code": diagnosis_code,
        "hospital": hospital,
    }
    policy_context["sources"] = {
        key: "card" for key, value in {
            "plan_name": plan_name, "member_name": member_name, "member_dob": member_dob,
            "sum_insured": sum_insured, "policy_number": card_policy_number,
        }.items() if value is not None
    }

    fields = {
        "patient_name": FieldValue(patient_name, "ocr", 0.9 if patient_name else None, patient_src, review_required=patient_name is None),
        "admission_date": FieldValue(admission_date, "ocr", 0.9 if admission_date else None, admission_src, review_required=admission_date is None),
        "discharge_date": FieldValue(discharge_date, "ocr", 0.9 if discharge_date else None, discharge_src, review_required=discharge_date is None),
        "diagnosis": FieldValue(diagnosis, "ocr", 0.9 if diagnosis else None, diagnosis_src, review_required=diagnosis is None),
        "total_billed": FieldValue(total_billed, "ocr", 0.9 if total_billed is not None else None, None, review_required=total_billed is None),
    }

    reasons: list[str] = []
    if dup_bills_within:
        reasons.append("DUPLICATE_BILL")
    if any(tc.get("mismatch") for tc in total_checks):
        reasons.append("TOTAL_MISMATCH")

    facts = ClaimFacts(
        fields=fields,
        lines=all_lines,
        reason_codes=reasons,
        file_hashes=list(hashes or []),
        policy_context=policy_context,
    )

    details = {
        "extractor": "structured-ocr/v2",
        "fields": {
            k: {
                "value": str(v.value) if isinstance(v.value, Decimal) else v.value,
                "provenance": v.provenance,
                "confidence": v.confidence,
                "review_required": v.review_required,
            }
            for k, v in fields.items()
        },
        "lines": [
            {
                "description": l.description,
                "amount": str(l.amount) if l.amount is not None else None,
                "category": l.category,
                "confidence": l.confidence,
                "evidence": {
                    "file_id": l.evidence.file_id if l.evidence else None,
                    "page": l.evidence.page if l.evidence else None,
                    "bbox": l.evidence.bbox if l.evidence else None,
                    "line": l.evidence.line if l.evidence else None,
                },
            }
            for l in all_lines
        ],
        "observations": [],
        "policy_context": policy_context,
        "pages": [
            {"file_id": p.file_id, "filename": p.filename, "page": p.page, "page_type": p.page_type}
            for p in pages
        ],
        "bills": [
            {
                "file_id": b["file_id"],
                "filename": b["filename"],
                "page": b["page"],
                "bill_no": b["bill_no"],
                "bill_date": b["bill_date"],
                "hospital": b["hospital"],
                "stated_total": str(b["stated_total"]) if b["stated_total"] is not None else None,
                "line_sum": str(b["line_sum"]),
            }
            for b in bills
        ],
        "duplicate_bills_within_claim": dup_bills_within,
        "duplicate_bill_conflicts": duplicate_bill_conflicts,
        "total_checks": total_checks,
        "quality_signals": quality_signals,
        "cross_document_findings": cross_findings,
    }
    return facts, details, reasons
