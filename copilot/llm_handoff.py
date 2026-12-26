from __future__ import annotations

import json
import re
from typing import Any, Protocol

from copilot.foundry import AzureOpenAIClient, response_text
from copilot.models import AdjudicationPayload, Decision


NOTICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "partial", "reject", "query"]},
        "payable_amount": {"type": ["string", "null"]},
        "reason_codes": {"type": "array", "items": {"type": "string"}},
        "notice_en": {"type": "string"},
        "notice_hi": {"type": "string"},
        "clause_explanations": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "decision",
        "payable_amount",
        "reason_codes",
        "notice_en",
        "notice_hi",
        "clause_explanations",
    ],
    "additionalProperties": False,
}

SYSTEM_PROMPT = (
    "You are CommunicationAgent for Starr Health Claims Copilot, drafting crisp, audit-ready "
    "English and Hindi settlement/query notices and plain-language policy clause explanations.\n"
    "The input JSON is the IMMUTABLE deterministic adjudication output from PolicyCheckerAgent & RiskAnalystAgent.\n"
    "Rules:\n"
    "1. STRICT FIDELITY: Copy `decision`, `payable_amount`, and `reason_codes` verbatim into the matching output fields. "
    "Never recalculate money, reinterpret policy, override a decision, invent facts, or add new reason codes.\n"
    "2. NUMERIC GUARDRAIL: Do NOT mention any numeric value, percentage, date, or currency amount that is not explicitly present in the input JSON.\n"
    "3. CRISP COMMUNICATION (`notice_en` & `notice_hi`): Write concise, officer-ready, easy-to-scan notices covering: "
    "(a) preliminary status, (b) payable amount or hold status, (c) key blocking reasons/flags in plain language, and (d) clear next step for the officer/claimant.\n"
    "4. BILINGUAL ACCURACY: Ensure `notice_hi` uses clear, formal Hindi (Devanagari) faithfully matching `notice_en`.\n"
    "5. CLAUSE EXPLANATIONS: For each supplied cited policy clause, provide one concise sentence explaining how that clause applies to the claim.\n"
    "6. OUTPUT FORMAT: Return ONLY valid JSON matching the required schema."
)

NUMBER_RE = re.compile(r"(?<![\w])(?:₹\s*)?-?\d[\d,]*(?:\.\d+)?")
DECISION_RE = re.compile(r"\b(approve|approved|partial|partially|reject|rejected|query)\b", re.I)


def build_settlement_payload(
    decision: Decision | None,
    policy_document: dict[str, Any] | None = None,
    fraud_flags: list[str] | None = None,
) -> AdjudicationPayload:
    """Create a language-only view of the deterministic adjudication and citations."""
    clauses = (policy_document or {}).get("retrieved_clauses", [])
    citations = [
        (
            {
                "document": clause.get("document"),
                "page_number": clause.get("page_number"),
                "section_id": clause.get("section_id"),
                "raw_text": clause.get("raw_text", clause.get("text", "")),
            }
        )
        for clause in clauses
        if isinstance(clause, dict)
    ]
    return AdjudicationPayload.from_decision(
        decision,
        fraud_flags=fraud_flags or (),
        citations=citations,
    )


def build_settlement_messages(
    payload: AdjudicationPayload,
) -> list[dict[str, Any]]:
    """Build a PII-minimized language-only prompt from adjudication output."""
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                payload.as_dict(), ensure_ascii=False, separators=(",", ":")
            ),
        },
    ]


class LLMClient(Protocol):
    def complete(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        ...


class DisabledLLMClient:
    """Default no-op client when Foundry credentials are not configured."""

    def complete(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "status": "disabled",
            "response": None,
            "message_count": len(messages),
        }


class FoundryNoticeClient:
    """Calls the configured gpt-4.1-mini deployment for post-adjudication language only."""

    def __init__(self, client: AzureOpenAIClient) -> None:
        if client.chat_deployment != "gpt-4.1-mini":
            raise ValueError(
                "AZURE_OPENAI_CHAT_DEPLOYMENT must be gpt-4.1-mini"
            )
        self.client = client

    def complete(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        response = self.client.create_response(
            messages,
            text_format={
                "type": "json_schema",
                "name": "claim_notice",
                "strict": True,
                "schema": NOTICE_SCHEMA,
            },
        )
        parsed = json.loads(response_text(response))
        if not isinstance(parsed, dict):
            raise ValueError("Foundry notice response was not a JSON object")
        return {"status": "ok", "model": self.client.chat_deployment, "response": parsed}


def _validate_notice(
    payload: AdjudicationPayload, response: Any
) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {"status": "rejected", "error": "NOTICE_RESPONSE_INVALID"}
    expected = payload.as_dict()
    if (
        response.get("decision") != expected["decision"]
        or response.get("payable_amount") != expected["payable_amount"]
        or response.get("reason_codes") != expected["reason_codes"]
    ):
        return {"status": "rejected", "error": "ADJUDICATION_FIELDS_MISMATCH"}
    for key in ("notice_en", "notice_hi"):
        text = response.get(key)
        if not isinstance(text, str):
            return {"status": "rejected", "error": "NOTICE_TEXT_INVALID"}
        decision_aliases = {
            "approve": {"approve", "approved"},
            "partial": {"partial", "partially"},
            "reject": {"reject", "rejected"},
            "query": {"query"},
        }
        mentioned_decisions = {word.casefold() for word in DECISION_RE.findall(text)}
        if payload.decision and mentioned_decisions - decision_aliases[payload.decision]:
            return {"status": "rejected", "error": "NOTICE_DECISION_MISMATCH"}
    explanations = response.get("clause_explanations")
    if not isinstance(explanations, list) or any(
        not isinstance(item, str) for item in explanations
    ):
        return {"status": "rejected", "error": "CLAUSE_EXPLANATIONS_INVALID"}

    allowed_numbers = {
        match.group(0).replace(",", "").replace("₹", "").strip()
        for match in NUMBER_RE.finditer(json.dumps(expected, ensure_ascii=False))
    }
    generated_text = " ".join(
        [response["notice_en"], response["notice_hi"], *explanations]
    )
    generated_numbers = {
        match.group(0).replace(",", "").replace("₹", "").strip()
        for match in NUMBER_RE.finditer(generated_text)
    }
    if not generated_numbers.issubset(allowed_numbers):
        return {"status": "rejected", "error": "NOTICE_NUMBER_MISMATCH"}
    return {"status": "ok", "response": response}


def hand_over_to_llm(
    payload: AdjudicationPayload,
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Draft language only after adjudication; reject any changed deterministic fields."""
    messages = build_settlement_messages(payload)
    if client is None:
        foundry = AzureOpenAIClient.from_environment()
        if foundry:
            client = FoundryNoticeClient(foundry)
        else:
            client = DisabledLLMClient()
    if payload.decision is None:
        return {
            "llm_mode": "disabled",
            "payload": payload.as_dict(),
            "llm_result": {"status": "disabled", "error": "ADJUDICATION_REQUIRED"},
        }
    result = client.complete(messages)
    validation = (
        _validate_notice(payload, result.get("response"))
        if result.get("status") == "ok"
        else result
    )
    return {
        "llm_mode": (
            "foundry"
            if isinstance(client, FoundryNoticeClient)
            else "disabled"
            if isinstance(client, DisabledLLMClient)
            else "injected"
        ),
        "payload": payload.as_dict(),
        "llm_result": validation,
    }
