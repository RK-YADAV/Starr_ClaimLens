from __future__ import annotations

from copilot.agents import ClaimLensOrchestrator, ClaimWorkflowState, PolicyRetriever
from copilot.agents.orchestrator import detect_scripts
from copilot.agents.policy_rag import (
    PolicyChunk,
    PolicyRetriever,
    chunk_policy_pages,
    chunk_text,
)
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


def test_policy_pdf_chunks_preserve_section_page_and_token_budget():
    text = " ".join(["coverage"] * 500)
    chunks = chunk_policy_pages(
        "family.pdf",
        [(2, f"Section 1.2 Room rent\n{text}")],
        max_tokens=600,
        min_tokens=300,
    )
    assert len(chunks) > 1
    assert all(chunk.section_id == "Section 1.2 Room rent" for chunk in chunks)
    assert all(chunk.page_number == 2 for chunk in chunks)
    assert all(chunk.raw_text == chunk.text for chunk in chunks)
    from copilot.agents.policy_rag import _estimated_tokens

    assert all(_estimated_tokens(chunk.text) <= 600 for chunk in chunks)


def test_policy_pdf_is_extracted_and_chunked_locally(tmp_path):
    path = tmp_path / "policy.pdf"

    text_lines = ["Section 3.1 Room Rent"] + ["room allowance applies"] * 100
    stream = "BT /F1 12 Tf 50 750 Td 18 TL "
    for line in text_lines:
        safe = line.replace(chr(92), chr(92)*2).replace("(", chr(92)+"(").replace(")", chr(92)+")")
        stream += f"({safe}) Tj T* "
    stream += "ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream.encode("ascii"))} >>\nstream\n{stream}\nendstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n{obj}\nendobj\n".encode("ascii"))
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(pdf)

    from copilot.agents.policy_rag import chunk_policy_pdf

    chunks = chunk_policy_pdf(path)
    assert chunks
    assert all(chunk.document == "policy.pdf" for chunk in chunks)
    assert all(chunk.section_id == "Section 3.1 Room Rent" for chunk in chunks)
    assert all(chunk.page_number == 1 for chunk in chunks)


def test_policy_retriever_hybrid_embedding_can_find_semantic_match():
    class FakeEmbeddingClient:
        def embed(self, texts):
            return [
                [1.0, 0.0]
                if "question" in text or "Room allowance" in text
                else [0.0, 1.0]
                for text in texts
            ]

    retriever = PolicyRetriever(
        [
            PolicyChunk(
                "policy.pdf",
                0,
                "Room allowance",
                section_id="3.1",
                page_number=5,
            ),
            PolicyChunk(
                "policy.pdf",
                1,
                "Waiting period",
                section_id="4.2",
                page_number=8,
            ),
        ],
        embedding_client=FakeEmbeddingClient(),
    )

    hits = retriever.search("question about permitted lodging", top_k=1)
    assert hits[0]["section_id"] == "3.1"
    assert hits[0]["page_number"] == 5
    assert hits[0]["raw_text"] == "Room allowance"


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
    assert result.communication["generation_source"] == "python_template"
    assert result.extraction_details["adjudication_payload"]["decision"] == result.decision.decision
    assert [entry.agent for entry in result.trace] == [
        "claim_assessor",
        "policy_checker",
        "risk_analyst",
        "communication_agent",
    ]
