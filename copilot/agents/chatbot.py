from __future__ import annotations

import json
import re
from typing import Any

from copilot.foundry import AzureOpenAIClient, response_text

CHATBOT_SYSTEM_PROMPT = (
    "You are ClaimLens Copilot Chat, an officer-assistance Q&A agent embedded inside the Starr Health Claims workbench.\n"
    "You answer questions strictly about the CURRENT claim's policy details, source documents, OCR/vision extraction, "
    "bill lines, deterministic calculation trail, and risk/review flags.\n"
    "Rules:\n"
    "1. GROUNDING ONLY: Answer strictly from the provided JSON context. Cite exact filenames, page numbers, line numbers, "
    "section IDs, and currency amounts whenever present.\n"
    "2. NO SPECULATION: If a fact, clause, or policy term is absent from the context, state clearly what is missing and "
    "suggest the officer inspect the relevant source document or policy PDF.\n"
    "3. NO ADJUDICATION OVERRIDE: Never recalculate payable amounts or override the deterministic rule-engine decision.\n"
    "4. CRISP FORMAT: Keep answers direct, concise, and bullet-structured so an officer can verify them in seconds. "
    "Support both English and Hindi (Devanagari) questions."
)


class ClaimChatbotAgent:
    """Answers officer queries about a claim's policy details, sources, and evaluations."""

    name = "claim_chatbot"

    def __init__(self, client: AzureOpenAIClient | None = None) -> None:
        self.client = client

    def _deterministic_answer(
        self,
        question: str,
        context: dict[str, Any],
    ) -> tuple[str, list[str]]:
        q = question.casefold()
        claim_id = context.get("claim_id", "")
        policy = context.get("policy") or {}
        decision = context.get("decision") or {}
        fields = context.get("fields") or {}
        lines = context.get("bill_lines") or []
        files = context.get("source_documents") or []
        flags = context.get("flags") or []
        reasons = context.get("reason_codes") or []
        citations: list[str] = []
        bullets: list[str] = []

        if re.search(r"\b(policy|rule|clause|coverage|copay|co-pay|room|waiting|limit)\b", q):
            pnum = policy.get("policy_number") or "unmapped"
            ver = policy.get("version") or "unmapped"
            unresolved = policy.get("unresolved_rules") or []
            bullets.append(f"Policy assigned: {pnum} (version: {ver}).")
            if unresolved:
                bullets.append(f"Unresolved rules: {', '.join(unresolved)}.")
            else:
                bullets.append("All configured policy rules are resolved.")
            citations.append(f"policy:{pnum}")

        if re.search(r"\b(source|file|doc|pdf|jpg|png|image|ocr|evidence|page)\b", q):
            if files:
                for f in files[:6]:
                    name = f.get("filename", "document")
                    cls = f.get("classification", "unknown")
                    pgs = f.get("page_count", 1)
                    chars = f.get("char_count", 0)
                    bullets.append(f"{name}: classified as '{cls}', {pgs} pg(s), {chars} chars extracted.")
                    citations.append(name)
            else:
                bullets.append("No source documents are attached to this claim.")

        if re.search(r"\b(field|patient|name|date|admission|discharge|diagnosis|total|billed|amount)\b", q):
            for k in ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"):
                fv = fields.get(k) or {}
                val = fv.get("value")
                src = fv.get("source") or {}
                src_txt = f" [source: {src.get('filename') or src.get('file_id')}, p.{src.get('page')}]" if src.get("file_id") else ""
                bullets.append(f"{k.replace('_', ' ').title()}: {val if val is not None else 'Missing'}{src_txt}")

        if re.search(r"\b(bill|line|item|charge|table)\b", q):
            if lines:
                bullets.append(f"{len(lines)} bill line(s) extracted:")
                for ln in lines[:6]:
                    bullets.append(f"  - {ln.get('description')}: INR {ln.get('amount')} ({ln.get('category')})")
            else:
                bullets.append("No itemized bill lines were extracted.")

        if re.search(r"\b(flag|risk|fraud|mismatch|error|reason|why|decision|status|payable|query|hold)\b", q) or not bullets:
            dec = decision.get("decision") or "query"
            pay = decision.get("payable_amount")
            bullets.append(
                f"Claim {claim_id} decision is '{str(dec).upper()}' "
                f"(payable: {'INR ' + str(pay) if pay is not None else 'Held'})."
            )
            if flags:
                bullets.append("Active flags: " + ", ".join(str(f.get("check_id")) for f in flags) + ".")
            if reasons:
                bullets.append("Key reasons: " + ", ".join(reasons[:5]) + ".")

        answer = "\n".join(f"• {b}" for b in bullets)
        return answer, list(dict.fromkeys(citations))

    def answer(self, question: str, context: dict[str, Any]) -> dict[str, Any]:
        clean_q = question.strip()
        if not clean_q:
            return {
                "mode": "deterministic",
                "answer": "Please enter a question about this claim's policy, source documents, extracted fields, or flags.",
                "citations": [],
            }

        client = self.client
        if client is None:
            try:
                foundry = AzureOpenAIClient.from_environment()
                if foundry and foundry.chat_deployment == "gpt-4.1-mini":
                    client = foundry
            except ValueError:
                client = None

        if client is not None:
            try:
                messages = [
                    {"role": "system", "content": CHATBOT_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"Claim Context (JSON):\n{json.dumps(context, ensure_ascii=False, default=str)[:14000]}\n\n"
                            f"Officer Question: {clean_q}"
                        ),
                    },
                ]
                response = client.create_response(messages)
                text = response_text(response)
                return {
                    "mode": "foundry",
                    "model": client.chat_deployment,
                    "answer": text,
                    "citations": [f["filename"] for f in context.get("source_documents", []) if f.get("filename")][:5],
                }
            except Exception:
                pass

        answer, citations = self._deterministic_answer(clean_q, context)
        return {
            "mode": "deterministic",
            "answer": answer,
            "citations": citations,
        }
