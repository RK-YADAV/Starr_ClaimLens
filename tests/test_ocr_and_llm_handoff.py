from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from copilot.llm_handoff import (
    DisabledLLMClient,
    OllamaLLMClient,
    build_settlement_messages,
    build_settlement_payload,
    hand_over_to_llm,
)
from copilot.models import BillLine, ClaimFacts, Decision, Evidence, FieldValue
from copilot.ocr import (
    OcrDocumentResult,
    OcrPageResult,
    _score_quality,
    extract_policy_ocr,
    load_quality_config,
    run_ocr,
)
from copilot.pipeline import extract_document, extract_document_with_ocr


def test_quality_config_and_scoring():
    cfg = load_quality_config()
    assert "minimum_ocr_confidence" in cfg
    assert "low_quality_score" in cfg

    assert _score_quality(0.90, "good text", cfg) == (90, "good")
    assert _score_quality(0.50, "borderline", cfg) == (50, "review")
    assert _score_quality(0.20, "noisy", cfg) == (20, "low")
    assert _score_quality(None, "embedded text", cfg) == (100, "good")
    assert _score_quality(None, "   ", cfg) == (None, "unscored")


def test_ocr_document_result_properties():
    doc = OcrDocumentResult(
        path="scan.pdf",
        filename="scan.pdf",
        sha256="abc",
        pages=[
            OcrPageResult(page=1, text="Page one", confidence=0.80, quality_score=80, quality_band="good"),
            OcrPageResult(page=2, text="Page two", confidence=0.60, quality_score=60, quality_band="review"),
        ],
        available=True,
        engine="pytesseract",
    )
    assert doc.avg_confidence == 0.7
    assert doc.page_tuples == [(1, "Page one"), (2, "Page two")]
    assert "Page one" in doc.full_text
    assert "Page two" in doc.full_text
    as_dict = doc.as_dict()
    assert as_dict["page_count"] == 2
    assert as_dict["avg_confidence"] == 0.7


def test_extract_document_with_ocr_uses_run_ocr(tmp_path: Path):
    sample = tmp_path / "bill.pdf"
    sample.write_bytes(b"%PDF-1.4 fake")
    fake_result = OcrDocumentResult(
        path=str(sample),
        filename="bill.pdf",
        sha256="deadbeef",
        pages=[OcrPageResult(page=1, text="Hospital Charges Grand Total 500.00", confidence=0.92)],
        available=True,
        engine="pymupdf",
    )
    with patch("copilot.pipeline.run_ocr", return_value=fake_result):
        pages, category, available = extract_document(sample)
        ocr_doc, ocr_cat = extract_document_with_ocr(sample)
    assert available is True
    assert category == "bill"
    assert pages == [(1, "Hospital Charges Grand Total 500.00")]
    assert ocr_cat == "bill"
    assert ocr_doc.avg_confidence == 0.92


def test_extract_policy_ocr_truncates_text(tmp_path: Path):
    policy = tmp_path / "policy.pdf"
    policy.write_bytes(b"%PDF-1.4 fake")
    fake_result = OcrDocumentResult(
        path=str(policy),
        filename="policy.pdf",
        sha256="1234",
        pages=[OcrPageResult(page=1, text="A" * 100)],
        available=True,
        engine="pymupdf",
    )
    with patch("copilot.ocr.run_ocr", return_value=fake_result):
        out = extract_policy_ocr(policy, max_chars=25)
    assert len(out["text"]) == 25
    assert out["engine"] == "pymupdf"


def _sample_facts() -> ClaimFacts:
    return ClaimFacts(
        fields={
            "patient_name": FieldValue("Asha Rao", "extracted", 0.9, Evidence("f1", 1, "Asha Rao")),
            "admission_date": FieldValue("2026-01-01", "extracted", 0.88, Evidence("f1", 1, "01/01/2026")),
            "discharge_date": FieldValue("2026-01-03", "extracted", 0.87, Evidence("f1", 1, "03/01/2026")),
            "diagnosis": FieldValue("Dengue fever", "extracted", 0.85, Evidence("f1", 1, "Dengue fever")),
            "total_billed": FieldValue(Decimal("1000.00"), "extracted", 0.91, Evidence("f2", 1, "1000.00")),
        },
        lines=[
            BillLine("Room Rent", Decimal("600.00"), "room", Evidence("f2", 1, "Room Rent 600.00")),
            BillLine("Nursing", Decimal("400.00"), "nursing", Evidence("f2", 1, "Nursing 400.00")),
        ],
        reason_codes=["QUALITY_LOW_CONFIDENCE:patient_name"],
        evidence_conflicts=[],
    )


def test_build_settlement_payload_and_disabled_handoff(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "disabled")
    facts = _sample_facts()
    decision = Decision(
        decision="partial",
        payable_amount=Decimal("800.00"),
        reason_codes=["QUALITY_LOW_CONFIDENCE:patient_name"],
        calculation_steps=[],
        policy_version="v1",
        policy_hash="hash",
    )
    payload = build_settlement_payload(
        claim_id="CLM001",
        policy_number="POL-123",
        facts=facts,
        claim_documents=[
            {
                "file_id": "f2",
                "filename": "bill.pdf",
                "classification": "bill",
                "avg_confidence": 0.91,
                "pages": [(1, "Room Rent 600.00\nNursing 400.00\nGrand Total 1000.00")],
            }
        ],
        policy_document={"filename": "family_policy_wording.pdf", "text": "Room rent cap 500/day."},
        decision=decision,
    )
    messages = build_settlement_messages(payload)
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert "Room rent cap 500/day." in messages[1]["content"]
    assert "1000.00" in messages[1]["content"]

    result = hand_over_to_llm(payload, client=DisabledLLMClient())
    assert result["llm_mode"] == "disabled"
    assert result["llm_result"]["status"] == "disabled"
    assert result["claim_id"] == "CLM001"


def test_ollama_llm_client_parses_json_response():
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "message": {
            "content": json.dumps(
                {
                    "decision": "partial",
                    "recommended_payable_amount": "800.00",
                    "reasoning": "Room rent capped.",
                    "cited_clauses": ["Section 2.1"],
                    "missing_information": [],
                    "fraud_or_quality_concerns": [],
                }
            )
        }
    }
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.post.return_value = mock_resp

    with patch("copilot.llm_handoff.httpx.Client", return_value=mock_client):
        client = OllamaLLMClient(base_url="http://localhost:11434", model="llama3")
        res = client.complete([{"role": "user", "content": "hi"}])

    assert res["status"] == "ok"
    assert res["model"] == "llama3"
    assert res["response"]["decision"] == "partial"
    assert res["response"]["recommended_payable_amount"] == "800.00"
