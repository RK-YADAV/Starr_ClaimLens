from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from copilot.agents.policy_rag import PolicyRetriever
from copilot.agents.state import ClaimWorkflowState
from copilot.llm_handoff import LLMClient, build_settlement_payload, hand_over_to_llm
from copilot.pipeline import extract_facts
from copilot.policy import policy_for_number
from copilot.rules import adjudicate

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
LATIN_RE = re.compile(r"[A-Za-z]")


def detect_scripts(text: str) -> list[str]:
    scripts: list[str] = []
    if LATIN_RE.search(text):
        scripts.append("en")
    if DEVANAGARI_RE.search(text):
        scripts.append("hi")
    return scripts


class ClaimAssessorAgent:
    """Extracts structured claim facts, bill lines, and detects English/Hindi scripts."""

    name = "claim_assessor"

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        combined = "\n".join(
            text
            for doc in state.documents
            for _page, text in doc.get("pages", [])
            if text
        )
        state.detected_scripts = detect_scripts(combined)
        facts, details, reasons = extract_facts(state.documents, state.file_hashes)
        state.facts = facts
        state.extraction_details = details
        state.record(
            agent=self.name,
            status="ok" if combined.strip() else "needs_review",
            summary=(
                f"Extracted {len(facts.lines)} bill line(s) from {len(state.documents)} "
                f"document(s); scripts={state.detected_scripts or ['unknown']}."
            ),
            details={"reason_codes": reasons, "scripts": state.detected_scripts},
        )
        return state


class PolicyCheckerAgent:
    """Retrieves relevant policy clauses (EN/HI) and runs deterministic adjudication."""

    name = "policy_checker"

    def __init__(self, retriever: PolicyRetriever | None = None, top_k: int = 4) -> None:
        self.retriever = retriever
        self.top_k = top_k

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        diagnosis = ""
        if state.facts and state.facts.fields.get("diagnosis"):
            diagnosis = str(state.facts.fields["diagnosis"].value or "")
        categories = (
            " ".join(sorted({line.category for line in state.facts.lines}))
            if state.facts
            else ""
        )
        query = f"{diagnosis} {categories} room rent copay waiting period exclusion".strip()
        if self.retriever:
            state.policy_chunks = self.retriever.search(query, top_k=self.top_k)

        policy = policy_for_number(state.policy_number)
        state.policy_summary = {
            "policy_number": policy.policy_number,
            "version": policy.version,
            "unresolved_rules": list(policy.unresolved_rules),
            "retrieved_clause_count": len(state.policy_chunks),
        }
        if state.facts is not None:
            state.decision = adjudicate(state.facts, policy)
        state.record(
            agent=self.name,
            status="ok" if not policy.unresolved_rules else "needs_review",
            summary=(
                f"Policy {policy.policy_number} ({policy.version}); "
                f"retrieved {len(state.policy_chunks)} clause(s); "
                f"decision={state.decision.decision if state.decision else 'none'}."
            ),
            details=state.policy_summary,
        )
        return state


class RiskAnalystAgent:
    """Flags fraud/integrity risks: total mismatch, impossible dates, identity mismatch."""

    name = "risk_analyst"

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        flags: list[dict[str, Any]] = []
        facts = state.facts
        if facts is not None:
            if "TOTAL_MISMATCH" in facts.reason_codes:
                flags.append(
                    {
                        "code": "total_mismatch",
                        "severity": "medium",
                        "message": "Sum of bill lines differs from stated total billed.",
                    }
                )
            if "NAME_AGE_MISMATCH" in facts.reason_codes:
                flags.append(
                    {
                        "code": "name_age_mismatch",
                        "severity": "high",
                        "message": "Patient name or age differs across claim documents.",
                    }
                )
            if "OCR_UNAVAILABLE_OR_NO_TEXT" in facts.reason_codes:
                flags.append(
                    {
                        "code": "ocr_no_text",
                        "severity": "medium",
                        "message": "No readable text extracted; manual review required.",
                    }
                )
            adm = facts.fields.get("admission_date")
            dis = facts.fields.get("discharge_date")
            if adm and dis and adm.value and dis.value:
                try:
                    start = date.fromisoformat(str(adm.value))
                    end = date.fromisoformat(str(dis.value))
                    if end < start or start > date.today() or end > date.today():
                        flags.append(
                            {
                                "code": "impossible_dates",
                                "severity": "high",
                                "message": f"Admission {start} / discharge {end} dates are invalid.",
                            }
                        )
                except ValueError:
                    pass
            # Flag low-confidence OCR documents
            for doc in state.documents:
                conf = doc.get("avg_confidence")
                if isinstance(conf, (int, float)) and conf < 0.65:
                    flags.append(
                        {
                            "code": "low_ocr_confidence",
                            "severity": "medium",
                            "message": f"Low OCR confidence ({conf:.2f}) in {doc.get('filename')}.",
                        }
                    )

        weights = {"high": 0.4, "medium": 0.2, "low": 0.1}
        state.risk_flags = flags
        state.risk_score = min(1.0, round(sum(weights.get(f["severity"], 0.1) for f in flags), 2))
        state.record(
            agent=self.name,
            status="ok" if not flags else "flagged",
            summary=f"Identified {len(flags)} risk flag(s); risk_score={state.risk_score}.",
            details={"risk_flags": flags, "risk_score": state.risk_score},
        )
        return state


class CommunicationAgent:
    """Drafts a bilingual (English + Hindi) settlement summary / query notice."""

    name = "communication_agent"

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        decision = state.decision.decision if state.decision else "query"
        payable = (
            str(state.decision.payable_amount)
            if state.decision and state.decision.payable_amount is not None
            else None
        )
        reasons = ", ".join(state.decision.reason_codes) if state.decision else "pending_review"
        payable_en = f"INR {payable}" if payable is not None else "Pending review"
        payable_hi = f"₹{payable}" if payable is not None else "समीक्षा लंबित"

        en_text = (
            f"Claim {state.claim_id} ({state.policy_number}): "
            f"Preliminary status is '{decision.upper()}'. "
            f"Estimated payable amount: {payable_en}. "
            f"Notes/reasons: {reasons}."
        )
        hi_text = (
            f"दावा {state.claim_id} ({state.policy_number}): "
            f"प्रारंभिक स्थिति '{decision.upper()}' है। "
            f"अनुमानित देय राशि: {payable_hi}। "
            f"कारण/टिप्पणी: {reasons}।"
        )
        state.communication = {
            "en": en_text,
            "hi": hi_text,
            "primary": hi_text if state.language == "hi" else en_text,
        }
        state.record(
            agent=self.name,
            status="ok",
            summary=f"Drafted bilingual notice (primary={state.language}) for decision={decision}.",
        )
        return state


class ClaimLensOrchestrator:
    """Coordinates the 4-agent workflow + optional LLM handoff for settlement reasoning."""

    def __init__(
        self,
        retriever: PolicyRetriever | None = None,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.assessor = ClaimAssessorAgent()
        self.policy_checker = PolicyCheckerAgent(retriever=retriever)
        self.risk_analyst = RiskAnalystAgent()
        self.communicator = CommunicationAgent()
        self.llm_client = llm_client

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        self.assessor.run(state)
        self.policy_checker.run(state)
        self.risk_analyst.run(state)

        if state.facts is not None:
            policy_doc = (
                {
                    "retrieved_clauses": state.policy_chunks,
                    "text": "\n\n".join(c["text"] for c in state.policy_chunks),
                }
                if state.policy_chunks
                else None
            )
            payload = build_settlement_payload(
                claim_id=state.claim_id,
                policy_number=state.policy_number,
                facts=state.facts,
                claim_documents=state.documents,
                policy_document=policy_doc,
                decision=state.decision,
            )
            state.llm_handoff = hand_over_to_llm(payload, client=self.llm_client)

        self.communicator.run(state)
        return state
