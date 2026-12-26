from __future__ import annotations

import re
from datetime import date
from typing import Any

from copilot.agents.policy_rag import PolicyRetriever
from copilot.agents.state import ClaimWorkflowState
from copilot.evaluate import evaluate_extracted_claim, extract_claim_facts
from copilot.llm_handoff import LLMClient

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
            for _, text in doc.get("pages", [])
            if text
        )
        state.detected_scripts = detect_scripts(combined)
        facts, details, reasons = extract_claim_facts(
            state.documents, state.file_hashes
        )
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

    def __init__(
        self,
        retriever: PolicyRetriever | None = None,
        top_k: int = 4,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.retriever = retriever
        self.top_k = top_k
        self.llm_client = llm_client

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

        if state.facts is not None:
            hashes = state.file_hashes or [
                str(document.get("sha256") or "") for document in state.documents
            ]
            files = [
                {
                    "file_id": document.get("file_id"),
                    "filename": document.get("filename"),
                    "sha256": document.get("sha256"),
                    "classification": document.get("classification"),
                    "page_count": max(1, len(document.get("pages") or [])),
                }
                for document in state.documents
            ]
            _, details, state.decision = evaluate_extracted_claim(
                state.claim_id,
                state.policy_number,
                state.documents,
                hashes,
                state.facts,
                state.extraction_details,
                list(state.facts.reason_codes),
                files=files,
                record_fingerprints=False,
                load_core_policy=False,
                llm_client=self.llm_client,
            )
            state.extraction_details = details
            state.llm_handoff = details.get("llm_handoff") or {}
            policy = details.get("policy") or {}
            state.policy_summary = {
                "policy_number": policy.get("policy_number", state.policy_number),
                "version": policy.get("version"),
                "unresolved_rules": list(policy.get("unresolved_rules") or []),
                "retrieved_clause_count": len(state.policy_chunks),
            }
        else:
            state.policy_summary = {
                "policy_number": state.policy_number,
                "version": None,
                "unresolved_rules": ["claim_facts_unavailable"],
                "retrieved_clause_count": len(state.policy_chunks),
            }
        state.record(
            agent=self.name,
            status="ok" if not state.policy_summary["unresolved_rules"] else "needs_review",
            summary=(
                f"Policy {state.policy_summary['policy_number']} "
                f"({state.policy_summary['version'] or 'unmapped'}); "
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
        shared_flags = state.extraction_details.get("flags")
        if isinstance(shared_flags, list):
            flags.extend(
                {
                    "code": str(flag.get("check_id") or ""),
                    "severity": (
                        "medium" if flag.get("severity") == "review"
                        else "low" if flag.get("severity") == "quality"
                        else str(flag.get("severity") or "low")
                    ),
                    "message": str(flag.get("summary") or ""),
                }
                for flag in shared_flags
                if isinstance(flag, dict)
            )
            for document in state.documents:
                confidence = document.get("avg_confidence")
                if isinstance(confidence, (int, float)) and confidence < 0.65:
                    flags.append(
                        {
                            "code": "low_ocr_confidence",
                            "severity": "medium",
                            "message": (
                                f"Low OCR confidence ({confidence:.2f}) in "
                                f"{document.get('filename')}."
                            ),
                        }
                    )
        elif facts is not None:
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
        handoff_result = (state.llm_handoff.get("llm_result") or {})
        generated = (
            handoff_result.get("response")
            if handoff_result.get("status") == "ok"
            else None
        )
        generation_source = "python_template"
        if isinstance(generated, dict):
            en_text = str(generated.get("notice_en") or en_text)
            hi_text = str(generated.get("notice_hi") or hi_text)
            generation_source = "gpt-4.1-mini"
        state.communication = {
            "en": en_text,
            "hi": hi_text,
            "primary": hi_text if state.language == "hi" else en_text,
            "generation_source": generation_source,
        }
        state.record(
            agent=self.name,
            status="ok",
            summary=(
                f"Drafted bilingual notice (primary={state.language}, "
                f"source={generation_source}) for decision={decision}."
            ),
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
        self.policy_checker = PolicyCheckerAgent(
            retriever=retriever,
            llm_client=llm_client,
        )
        self.risk_analyst = RiskAnalystAgent()
        self.communicator = CommunicationAgent()
        self.llm_client = llm_client

    def run(self, state: ClaimWorkflowState) -> ClaimWorkflowState:
        self.assessor.run(state)
        self.policy_checker.run(state)
        self.risk_analyst.run(state)

        self.communicator.run(state)
        return state
