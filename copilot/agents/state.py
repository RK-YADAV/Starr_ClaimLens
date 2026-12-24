from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from copilot.models import ClaimFacts, Decision


@dataclass
class AgentTraceEntry:
    agent: str
    status: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ClaimWorkflowState:
    claim_id: str
    policy_number: str
    language: str = "en"
    documents: list[dict[str, Any]] = field(default_factory=list)
    file_hashes: list[str] = field(default_factory=list)
    detected_scripts: list[str] = field(default_factory=list)
    facts: ClaimFacts | None = None
    extraction_details: dict[str, Any] = field(default_factory=dict)
    policy_chunks: list[dict[str, Any]] = field(default_factory=list)
    policy_summary: dict[str, Any] = field(default_factory=dict)
    decision: Decision | None = None
    risk_flags: list[dict[str, Any]] = field(default_factory=list)
    risk_score: float = 0.0
    llm_handoff: dict[str, Any] = field(default_factory=dict)
    communication: dict[str, str] = field(default_factory=dict)
    trace: list[AgentTraceEntry] = field(default_factory=list)

    def record(
        self,
        agent: str,
        status: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.trace.append(
            AgentTraceEntry(
                agent=agent,
                status=status,
                summary=summary,
                details=details or {},
            )
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "policy_number": self.policy_number,
            "language": self.language,
            "detected_scripts": list(self.detected_scripts),
            "extraction_details": self.extraction_details,
            "policy_chunks": self.policy_chunks,
            "policy_summary": self.policy_summary,
            "decision": (
                {
                    "decision": self.decision.decision,
                    "payable_amount": (
                        str(self.decision.payable_amount)
                        if self.decision.payable_amount is not None
                        else None
                    ),
                    "reason_codes": list(self.decision.reason_codes),
                    "policy_version": self.decision.policy_version,
                }
                if self.decision
                else None
            ),
            "risk_flags": self.risk_flags,
            "risk_score": self.risk_score,
            "llm_handoff": self.llm_handoff,
            "communication": self.communication,
            "trace": [entry.as_dict() for entry in self.trace],
        }
