from __future__ import annotations

import re
from typing import Any

from copilot.agents import context, grounding
from copilot.narrative import inr

_INTENT_CUES: list[tuple[str, tuple[str, ...]]] = [
    ("room", ("room", "rent", "icu", "ward", "proportion", "4.2", "कमरा", "किराया", "आईसीयू")),
    ("copay", ("co-pay", "copay", "co pay", "सह-भुगतान")),
    ("sublimit", ("cap", "sub-limit", "sublimit", "cataract", "limit", "सीमा", "मोतियाबिंद")),
    ("nonpayable", ("non-payable", "nonpayable", "excluded", "kit", "toiletries", "gloves", "5.1", "अदेय", "बहिष्कृत")),
    ("waiting", ("waiting", "start date", "30 days", "24 months", "inception", "प्रतीक्षा", "आरंभ तिथि")),
    ("duplicate", ("duplicate", "repeated", "same bill", "another claim", "डुप्लिकेट", "दोहराया")),
    ("identity", ("name", "age", "same patient", "mismatch", "नाम", "आयु")),
    ("dates", ("date", "admission", "discharge", "nights", "तिथि", "भर्ती", "छुट्टी")),
    ("arithmetic", ("total", "add up", "sum", "stated", "योग", "कुल")),
    ("documents", ("document", "source", "ocr", "scan", "confidence", "page", "दस्तावेज़", "स्कैन")),
    ("clause", ("§", "section", "clause", "policy says", "धारा", "नियम")),
    ("core", ("core", "system", "soap", "submitted", "synced", "कोर", "प्रणाली")),
    ("notice", ("letter", "notice", "claimant", "message", "पत्र", "सूचना")),
    ("explain_all", ("explain", "summary", "overview", "everything", "पूरा", "सारांश")),
    ("next", ("what should i", "next step", "check", "आगे क्या", "जाँच")),
    ("decision", ("why", "held", "query", "status", "decision", "payable", "approve", "reject", "क्यों", "रोका", "स्थिति", "निर्णय", "देय")),
]


def detect_language(question: str, requested: str = "auto") -> str:
    if requested in ("en", "hi"):
        return requested
    return "hi" if re.search(r"[\u0900-\u097F]", question or "") else "en"


def detect_intents(question: str, history: list[dict[str, str]] | None = None) -> set[str]:
    low = (question or "").casefold()
    found: set[str] = set()
    for intent, cues in _INTENT_CUES:
        if any(c in low for c in cues):
            found.add(intent)
    if not found and history:
        for turn in reversed(history):
            if turn.get("role") == "user":
                prev = detect_intents(turn.get("text", ""), None)
                if prev:
                    found.update(prev)
                    break
    return found or {"decision", "next"}


def answer_question(
    ctx: context.ClaimContext,
    question: str,
    *,
    history: list[dict[str, str]] | None = None,
    language: str = "auto",
) -> dict[str, Any]:
    lang = detect_language(question, language)
    intents = detect_intents(question, history)
    dec = ctx.decision.get("decision", "query")
    billed = ctx.decision.get("billed")
    payable = ctx.decision.get("payable")
    open_items = ctx.decision.get("open_items", 0)

    if lang == "hi":
        ans = f"दावा {ctx.claim_id} का निर्णय {dec.upper()} है। बिल राशि {inr(billed)} और देय राशि {inr(payable)} है ({open_items} खुली मदें)।"
    else:
        ans = f"Claim {ctx.claim_id} is {dec.upper()}: billed {inr(billed)}, payable {inr(payable)}, with {open_items} open item(s)."

    breakdown: list[str] = []
    evidence: list[dict[str, str]] = []
    policy_items: list[dict[str, str]] = []

    if "decision" in intents or "explain_all" in intents:
        for wf in ctx.waterfall:
            sec = f" {wf['section']}" if wf.get("section") else ""
            breakdown.append(f"{wf['label']}: {inr(wf['amount'])}{sec}")
    if "documents" in intents:
        for doc in ctx.documents:
            evidence.append({"text": f"{doc['filename']} ({doc['classification']}, {doc['page_count']} p.)", "ref": doc["filename"] or "", "fact_id": ""})
    if "duplicate" in intents or "identity" in intents or "dates" in intents or "arithmetic" in intents or "decision" in intents:
        for fl in ctx.flags:
            txt = fl.get("summary") or fl.get("request") or ""
            if txt:
                breakdown.append(txt)
    if "core" in intents:
        breakdown.append(f"Core policy status: {ctx.core.get('status') or 'not_synced'}.")
    if "room" in intents or "copay" in intents or "sublimit" in intents or "nonpayable" in intents or "clause" in intents:
        for wf in ctx.waterfall:
            if wf.get("section"):
                policy_items.append({"section": wf["section"], "quote": wf.get("quote") or "", "applies": wf["label"], "fact_id": ""})

    next_step = ctx.next_steps[0] if ctx.next_steps else "Review the claim details before confirming."
    sections = {
        "answer": ans,
        "breakdown": breakdown,
        "evidence": evidence,
        "policy": policy_items,
        "next_step": next_step,
    }
    plain_parts = [ans]
    if breakdown:
        plain_parts.extend(breakdown)
    if next_step:
        plain_parts.append(f"Next step: {next_step}")

    return {
        "answer": "\n".join(plain_parts),
        "sections": sections,
        "mode": "deterministic",
        "legacy_mode": "deterministic",
        "provider": None,
        "model": None,
        "language": lang,
        "citations": [{"ref": e["ref"], "file_id": "", "page": 1} for e in evidence],
        "fact_ids": [f.id for f in ctx.facts[:10]],
        "follow_ups": ["Explain the payable", "Why is it held?", "Documents & OCR", "What should I check?"],
        "fallback_reason": "llm_unavailable",
    }


class ClaimChatbotAgent:
    """Backward-compatible wrapper around the grounded deterministic chat composer."""

    def answer(self, ctx: context.ClaimContext, question: str, *, history: list[dict[str, str]] | None = None, language: str = "auto") -> dict[str, Any]:
        return answer_question(ctx, question, history=history, language=language)
