from __future__ import annotations

from copilot.agents import ClaimLensOrchestrator, ClaimWorkflowState, PolicyRetriever
from copilot.agents.orchestrator import detect_scripts
from copilot.agents.policy_rag import PolicyChunk, chunk_text
from copilot.llm_handoff import DisabledLLMClient


def test_detect_scripts_english_and_hindi():
    assert detect_scripts("Patient Name: Asha Rao") == ["en"]
    assert detect_scripts("रोगी का नाम: आशा राव") == ["hi"]
    assert detect_scripts("Patient आशा राव Room Rent") == ["en", "hi"]
    assert detect_scripts("12345") == []


def test_policy_retriever_supports_english_and_hindi():
    chunks = [
        PolicyChunk("policy.pdf", 0, "Room rent limit is 5000 per day with proportional deduction."),
        PolicyChunk("policy.pdf", 1, "कमरा किराया सीमा और सह-भुगतान नियम लागू होंगे।"),
        PolicyChunk("policy.pdf", 2, "Cataract surgery waiting period is 24 months."),
    ]
    retriever = PolicyRetriever(chunks)

    en_hits = retriever.search("room rent limit", top_k=2)
    assert en_hits
    assert en_hits[0]["chunk_index"] == 0

    hi_hits = retriever.search("कमरा किराया", top_k=2)
    assert hi_hits
    assert hi_hits[0]["chunk_index"] == 1


def test_chunk_text_creates_overlapping_chunks():
    text = " ".join(["clause"] * 200)
    chunks = chunk_text("family.pdf", text, chunk_size=200, overlap=50)
    assert len(chunks) > 1
    assert chunks[0].document == "family.pdf"
    assert chunks[0].chunk_index == 0


def test_multi_agent_orchestrator_end_to_end():
    retriever = PolicyRetriever(
        [
            PolicyChunk("family.pdf", 0, "Dengue fever hospitalization covered. Room rent cap applies."),
            PolicyChunk("family.pdf", 1, "Waiting period for pre-existing diseases is 36 months."),
        ]
    )
    state = ClaimWorkflowState(
        claim_id="CLM001",
        policy_number="POL-DEMO",
        language="hi",
        documents=[
            {
                "file_id": "d1",
                "filename": "discharge.pdf",
                "classification": "discharge",
                "avg_confidence": 0.90,
                "pages": [
                    (
                        1,
                        "Patient Name: Asha Rao\n"
                        "Admission Date: 01/01/2026\n"
                        "Discharge Date: 03/01/2026\n"
                        "Diagnosis: Dengue fever\n"
                        "टिप्पणी: रोगी को छुट्टी दी गई।\n",
                    )
                ],
            },
            {
                "file_id": "b1",
                "filename": "bill.pdf",
                "classification": "bill",
                "avg_confidence": 0.55,
                "pages": [
                    (
                        1,
                        "Room Rent Rs. 200.00\n"
                        "Grand Total: 1000.00\n",
                    )
                ],
            },
        ],
        file_hashes=["h1", "h2"],
    )
    orchestrator = ClaimLensOrchestrator(
        retriever=retriever,
        llm_client=DisabledLLMClient(),
    )
    result = orchestrator.run(state)

    assert result.detected_scripts == ["en", "hi"]
    assert len(result.policy_chunks) >= 1
    assert result.risk_score > 0.0
    flag_codes = {f["code"] for f in result.risk_flags}
    assert "total_mismatch" in flag_codes
    assert "low_ocr_confidence" in flag_codes
    assert "en" in result.communication and "hi" in result.communication
    assert result.communication["primary"] == result.communication["hi"]
    assert [entry.agent for entry in result.trace] == [
        "claim_assessor",
        "policy_checker",
        "risk_analyst",
        "communication_agent",
    ]
