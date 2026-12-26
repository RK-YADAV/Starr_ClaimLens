from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENT = Decimal("0.01")

_MONTHS = {
    "jan": 1, "january": 1, "जनवरी": 1,
    "feb": 2, "february": 2, "फ़रवरी": 2, "फरवरी": 2,
    "mar": 3, "march": 3, "मार्च": 3,
    "apr": 4, "april": 4, "अप्रैल": 4,
    "may": 5, "मई": 5,
    "jun": 6, "june": 6, "जून": 6,
    "jul": 7, "july": 7, "जुलाई": 7,
    "aug": 8, "august": 8, "अगस्त": 8,
    "sep": 9, "sept": 9, "september": 9, "सितंबर": 9,
    "oct": 10, "october": 10, "अक्टूबर": 10,
    "nov": 11, "november": 11, "नवंबर": 11,
    "dec": 12, "december": 12, "दिसंबर": 12,
}

_MONEY_RE = re.compile(r"(?:₹|Rs\.?|INR)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", re.IGNORECASE)
_PCT_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:%|percent|प्रतिशत)", re.IGNORECASE)
_SEC_RE = re.compile(r"(?:§|section|धारा)\s*(\d+\.\d+)", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
_TEXT_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z\u0900-\u097F]+)\s+(\d{4})\b")
_PARTIAL_DMY_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?![/-]\d)")
_PARTIAL_TEXT_DATE_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z\u0900-\u097F]+)\b")
_PARTIAL_MONTH_DAY_RE = re.compile(r"\b([A-Za-z\u0900-\u097F]+)\s+(\d{1,2})\b")
_CLAIM_ID_RE = re.compile(r"\bCLM\d+\b", re.IGNORECASE)
_BILL_ID_RE = re.compile(r"\b[A-Z]{2,5}/\d{4}/\d{3,}\b")
_NUMBER_RE = re.compile(r"(?<![\w])\d[\d,]*(?:\.\d+)?(?![\w])")
_COUNT_RE = re.compile(
    r"\b\d+\s+(?:open\s+)?(?:items?|documents?|pages?|days?|months?|years?|nights?|lines?|bills?)\b",
    re.IGNORECASE,
)


def _canon_money(raw: str) -> set[str]:
    clean = raw.replace(",", "")
    try:
        d = Decimal(clean).quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return set()
    out = {f"{d:.2f}"}
    if d == d.to_integral_value():
        out.add(str(int(d)))
    return out


def normalise_tokens(text: str) -> set[str]:
    if not text:
        return set()
    tokens: set[str] = set()
    for m in _MONEY_RE.finditer(text):
        tokens.update(_canon_money(m.group(1)))
    for m in _PCT_RE.finditer(text):
        tokens.add(f"{m.group(1)}%")
    for m in _SEC_RE.finditer(text):
        tokens.add(f"§{m.group(1)}")
    for m in _ISO_DATE_RE.finditer(text):
        tokens.add(m.group(1))
        _, month, day = m.group(1).split("-")
        tokens.add(f"--{month}-{day}")
    for m in _DMY_DATE_RE.finditer(text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            tokens.add(f"{y:04d}-{mo:02d}-{d:02d}")
            tokens.add(f"--{mo:02d}-{d:02d}")
    for m in _TEXT_DATE_RE.finditer(text):
        mo = _MONTHS.get(m.group(2).casefold())
        if mo:
            day = int(m.group(1))
            tokens.add(f"{int(m.group(3)):04d}-{mo:02d}-{day:02d}")
            tokens.add(f"--{mo:02d}-{day:02d}")
    for m in _PARTIAL_DMY_RE.finditer(text):
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            tokens.add(f"--{month:02d}-{day:02d}")
    for m in _PARTIAL_TEXT_DATE_RE.finditer(text):
        month = _MONTHS.get(m.group(2).casefold())
        day = int(m.group(1))
        if month and 1 <= day <= 31:
            tokens.add(f"--{month:02d}-{day:02d}")
    for m in _PARTIAL_MONTH_DAY_RE.finditer(text):
        month = _MONTHS.get(m.group(1).casefold())
        day = int(m.group(2))
        if month and 1 <= day <= 31:
            tokens.add(f"--{month:02d}-{day:02d}")
    for m in _CLAIM_ID_RE.finditer(text):
        tokens.add(m.group(0).upper())
    for m in _BILL_ID_RE.finditer(text):
        tokens.add(m.group(0).upper())
    protected_spans = [
        m.span()
        for pattern in (
            _MONEY_RE,
            _PCT_RE,
            _SEC_RE,
            _ISO_DATE_RE,
            _DMY_DATE_RE,
            _TEXT_DATE_RE,
            _CLAIM_ID_RE,
            _BILL_ID_RE,
        )
        for m in pattern.finditer(text)
    ]
    count_spans = [m.span() for m in _COUNT_RE.finditer(text)]
    for match in _NUMBER_RE.finditer(text):
        if any(start <= match.start() < end for start, end in protected_spans):
            continue
        raw = match.group(0).replace(",", "")
        if "." in raw or len(raw) >= 3 or any(
            start <= match.start() < end for start, end in count_spans
        ):
            try:
                value = Decimal(raw)
            except InvalidOperation:
                continue
            tokens.add(f"{value:.2f}" if "." in raw else str(int(value)))
    return tokens


def unsupported(text: str, allowed: set[str]) -> list[str]:
    found = normalise_tokens(text)
    return sorted(t for t in found if t not in allowed)


def decision_contradiction(text: str, decision: str, lang: str = "en") -> str | None:
    low = (text or "").casefold()
    dec = (decision or "").casefold()
    if dec == "approve":
        if re.search(r"\bpartial(?:ly)?\b", low) or "आंशिक" in low:
            return "partial"
        for phrase in (
            "rejected",
            "not payable",
            "not approved",
            "अस्वीकृत",
            "अस्वीकृति",
            "स्वीकृत नहीं",
        ):
            if phrase in low:
                return phrase
    elif dec == "partial":
        for phrase in (
            "rejected",
            "approved in full",
            "fully approved",
            "पूर्ण रूप से स्वीकृत",
            "पूरी तरह से स्वीकृत",
            "अस्वीकृत",
        ):
            if phrase in low:
                return phrase
    elif dec == "reject":
        if re.search(r"\bpartial(?:ly)?\b", low) or "आंशिक" in low:
            return "partial"
        if "approved" in low and "not approved" not in low:
            return "approved"
        if "स्वीकृत" in low and "अस्वीकृत" not in low and "स्वीकृत नहीं" not in low:
            return "स्वीकृत"
    elif dec == "query":
        if re.search(r"\b(?:is|has been)\s+approved\b", low) and "cannot" not in low and "partially" not in low:
            return "approved"
        if re.search(r"\b(?:is|has been)\s+rejected\b", low):
            return "rejected"
    return None


_FORBIDDEN_CLAIMANT_WORDS = ("fraud", "tamper", "tampering", "forged", "forgery", "धोखाधड़ी")


def claimant_safe(
    text: str,
    *,
    member_name: str | None = None,
    policy_number: str | None = None,
) -> list[str]:
    hits: list[str] = []
    low = (text or "").casefold()
    for word in _FORBIDDEN_CLAIMANT_WORDS:
        if word in low:
            hits.append(word)
    for m in _CLAIM_ID_RE.finditer(text or ""):
        hits.append(m.group(0))
    for m in re.finditer(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]{4,}\b", text or ""):
        hits.append(m.group(0))
    if policy_number and policy_number.casefold() in low:
        hits.append(policy_number)
    if member_name and len(member_name.strip()) >= 3 and member_name.strip().casefold() in low:
        hits.append(member_name)
    return hits
