from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx

from copilot.models import ClaimFacts, Decision
from copilot.rules import PolicyRules


SYSTEM_PROMPT = (
    "You are an insurance claim-settlement assistant. "
    "You receive structured OCR-extracted claim documents, extracted claim fields, "
    "policy wording excerpts, and (when available) deterministic rule-engine outputs. "
    "Analyze coverage, room-rent proportionality, sub-limits, waiting periods, exclusions, "
    "and co-pay strictly based on the provided evidence. "
    "Respond ONLY with a valid JSON object containing: "
    "decision ('approve' | 'partial' | 'reject' | 'query'), "
    "recommended_payable_amount (string decimal or null), "
    "reasoning (concise explanation), "
    "cited_clauses (list of strings), "
    "missing_information (list of strings), "
    "fraud_or_quality_concerns (list of strings)."
)


@dataclass
class SettlementHandoffPayload:
    claim_id: str
    policy_number: str
    claim_fields: dict[str, Any]
    bill_lines: list[dict[str, Any]]
    claim_documents: list[dict[str, Any]]
    policy_document: dict[str, Any] | None
    policy_rules: dict[str, Any] | None
    deterministic_decision: dict[str, Any] | None
    reason_codes: list[str]
    evidence_conflicts: list[str]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    return value


def _serialize_policy_rules(policy: PolicyRules | None) -> dict[str, Any] | None:
    if policy is None:
        return None
    return {
        "policy_number": policy.policy_number,
        "version": policy.version,
        "source_sha256": policy.source_sha256,
        "coverage_clause": policy.coverage_clause.as_dict() if policy.coverage_clause else None,
        "room_rent_limit_per_day": _json_safe(policy.room_rent_limit_per_day),
        "room_rent_clause": policy.room_rent_clause.as_dict() if policy.room_rent_clause else None,
        "linked_charge_groups": sorted(policy.linked_charge_groups),
        "copay_percent": _json_safe(policy.copay_percent),
        "copay_min_age": policy.copay_min_age,
        "exclusions": {k: v.as_dict() for k, v in policy.exclusions.items()},
        "sub_limits": {
            k: {"cap": _json_safe(cap), "clause_ref": ref.as_dict()}
            for k, (cap, ref) in policy.sub_limits.items()
        },
        "waiting_periods": {
            k: {"days": wp.days, "months": wp.months, "clause_ref": wp.clause_ref.as_dict()}
            for k, wp in policy.waiting_periods.items()
        },
        "unresolved_rules": list(policy.unresolved_rules),
    }


def _serialize_decision(decision: Decision | None) -> dict[str, Any] | None:
    if decision is None:
        return None
    return {
        "decision": decision.decision,
        "payable_amount": _json_safe(decision.payable_amount),
        "reason_codes": list(decision.reason_codes),
        "policy_version": decision.policy_version,
        "policy_hash": decision.policy_hash,
        "calculation_steps": [
            {
                "rule_id": s.rule_id,
                "line_description": s.line_description,
                "inputs": {k: _json_safe(v) for k, v in s.inputs.items()},
                "output": _json_safe(s.output),
                "clause_ref": s.clause_ref,
            }
            for s in decision.calculation_steps
        ],
    }


def build_settlement_payload(
    claim_id: str,
    policy_number: str,
    facts: ClaimFacts,
    claim_documents: list[dict[str, Any]],
    policy_document: dict[str, Any] | None = None,
    policy_rules: PolicyRules | None = None,
    decision: Decision | None = None,
    max_doc_chars: int = 8000,
) -> SettlementHandoffPayload:
    """Assemble OCR-extracted claim and policy information for LLM settlement."""
    fields = {
        name: {
            "value": _json_safe(fv.value),
            "confidence": fv.confidence,
            "provenance": fv.provenance,
            "review_required": fv.review_required,
            "source": fv.source.__dict__ if fv.source else None,
        }
        for name, fv in facts.fields.items()
    }
    lines = [
        {
            "description": line.description,
            "amount": _json_safe(line.amount),
            "category": line.category,
            "confidence": line.confidence,
            "review_required": line.review_required,
            "evidence": line.evidence.__dict__ if line.evidence else None,
        }
        for line in facts.lines
    ]
    trimmed_docs = []
    for doc in claim_documents:
        pages_text = "\n".join(
            f"[Page {p}] {t}" for p, t in doc.get("pages", []) if t and t.strip()
        )
        trimmed_docs.append(
            {
                "file_id": doc.get("file_id"),
                "filename": doc.get("filename"),
                "classification": doc.get("classification"),
                "avg_confidence": doc.get("avg_confidence"),
                "text": pages_text[:max_doc_chars],
            }
        )
    return SettlementHandoffPayload(
        claim_id=claim_id,
        policy_number=policy_number,
        claim_fields=fields,
        bill_lines=lines,
        claim_documents=trimmed_docs,
        policy_document=policy_document,
        policy_rules=_serialize_policy_rules(policy_rules),
        deterministic_decision=_serialize_decision(decision),
        reason_codes=list(dict.fromkeys(facts.reason_codes)),
        evidence_conflicts=list(dict.fromkeys(facts.evidence_conflicts)),
    )


def build_settlement_messages(payload: SettlementHandoffPayload) -> list[dict[str, str]]:
    """Build chat messages (system + user) ready for an LLM chat endpoint."""
    user_content = (
        "Please analyze the following claim and policy data extracted via OCR "
        "and provide a settlement recommendation as JSON.\n\n"
        + json.dumps(payload.as_dict(), ensure_ascii=False, indent=2, default=str)
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


class LLMClient(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        ...


class DisabledLLMClient:
    """Default no-op client when LLM_MODE is disabled."""

    def complete(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        return {
            "status": "disabled",
            "response": None,
            "message_count": len(messages),
        }


class OllamaLLMClient:
    """HTTP client targeting an Ollama-compatible /api/chat endpoint."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.base_url = (base_url or os.getenv("LLM_BASE_URL", "http://ollama:11434")).rstrip("/")
        self.model = model or os.getenv("LLM_MODEL", "")
        self.timeout_seconds = timeout_seconds

    def complete(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        if not self.model:
            return {"status": "error", "error": "LLM_MODEL_NOT_CONFIGURED", "response": None}
        url = f"{self.base_url}/api/chat"
        body = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "format": "json",
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            resp = client.post(url, json=body)
            resp.raise_for_status()
            data = resp.json()
        content = (data.get("message") or {}).get("content", "")
        parsed: Any = content
        if isinstance(content, str) and content.strip():
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                parsed = {"raw_text": content}
        return {
            "status": "ok",
            "model": self.model,
            "response": parsed,
        }


def hand_over_to_llm(
    payload: SettlementHandoffPayload,
    client: LLMClient | None = None,
) -> dict[str, Any]:
    """Hand off the OCR-extracted claim + policy payload to the configured LLM."""
    mode = os.getenv("LLM_MODE", "disabled").strip().lower()
    messages = build_settlement_messages(payload)
    if client is None:
        if mode == "ollama":
            client = OllamaLLMClient()
        else:
            client = DisabledLLMClient()
    llm_result = client.complete(messages)
    return {
        "llm_mode": mode,
        "claim_id": payload.claim_id,
        "policy_number": payload.policy_number,
        "payload": payload.as_dict(),
        "messages": messages,
        "llm_result": llm_result,
    }
