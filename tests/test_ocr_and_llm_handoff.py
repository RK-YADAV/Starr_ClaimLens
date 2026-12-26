from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from copilot.llm_handoff import (
    DisabledLLMClient,
    FoundryNoticeClient,
    build_settlement_messages,
    build_settlement_payload,
    hand_over_to_llm,
)
from copilot.foundry import AzureOpenAIClient
from copilot.models import Decision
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
        engine="gpt-4.1-mini-vision",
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


def test_build_settlement_payload_and_disabled_handoff(monkeypatch):
    for key in (
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_CHAT_DEPLOYMENT",
    ):
        monkeypatch.delenv(key, raising=False)
    decision = Decision(
        decision="partial",
        payable_amount=Decimal("800.00"),
        reason_codes=["QUALITY_LOW_CONFIDENCE:patient_name"],
        calculation_steps=[],
        policy_version="v1",
        policy_hash="hash",
    )
    payload = build_settlement_payload(
        decision=decision,
        policy_document={
            "retrieved_clauses": [
                {
                    "section_id": "2.1",
                    "page_number": 4,
                    "raw_text": "Room rent cap 500/day.",
                }
            ]
        },
    )
    messages = build_settlement_messages(payload)
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert "Room rent cap 500/day." in messages[1]["content"]
    assert "800.00" in messages[1]["content"]
    assert "Asha Rao" not in messages[1]["content"]

    result = hand_over_to_llm(payload, client=DisabledLLMClient())
    assert result["llm_mode"] == "disabled"
    assert result["llm_result"]["status"] == "disabled"
    assert result["payload"]["decision"] == "partial"


def test_foundry_notice_client_uses_strict_json_schema():
    client = AzureOpenAIClient(
        endpoint="https://example.services.ai.azure.com/api/projects/test/openai/v1",
        api_key="test-key",
        chat_deployment="gpt-4.1-mini",
    )
    client.create_response = MagicMock(  # type: ignore[method-assign]
        return_value={
            "output": [
                {
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps(
                                {
                                    "decision": "partial",
                                    "payable_amount": "800.00",
                                    "reason_codes": ["ROOM_RENT_LIMIT"],
                                    "notice_en": "Partial settlement: INR 800.00.",
                                    "notice_hi": "आंशिक निपटान: ₹800.00.",
                                    "clause_explanations": ["Room rent limit applies."],
                                }
                            ),
                        }
                    ]
                }
            ]
        }
    )
    foundry_client = FoundryNoticeClient(client)
    result = foundry_client.complete([{"role": "user", "content": "{}"}])

    assert result["status"] == "ok"
    assert result["model"] == "gpt-4.1-mini"
    assert result["response"]["decision"] == "partial"
    assert client.create_response.call_args.kwargs["text_format"]["strict"] is True


def test_foundry_client_normalizes_responses_endpoint_and_orders_embeddings():
    client = AzureOpenAIClient(
        endpoint=(
            "https://example.services.ai.azure.com/api/projects/project-id/"
            "openai/v1/responses"
        ),
        api_key="test-key",
        embedding_deployment="text-embedding-3-small",
    )
    assert client.api_base.endswith("/api/projects/project-id/openai/v1")
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "data": [
            {"index": 1, "embedding": [0.0, 1.0]},
            {"index": 0, "embedding": [1.0, 0.0]},
        ]
    }
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.post.return_value = response

    with patch("copilot.foundry.httpx.Client", return_value=mock_client):
        vectors = client.embed(["clause one", "clause two"])

    assert vectors == [[1.0, 0.0], [0.0, 1.0]]
    args, kwargs = mock_client.post.call_args
    assert args[0].endswith(
        "/openai/deployments/text-embedding-3-small/embeddings"
    )
    assert kwargs["params"] == {"api-version": "2024-02-01"}
    assert kwargs["headers"]["api-key"] == "test-key"
    assert kwargs["json"] == {"input": ["clause one", "clause two"]}


def test_notice_mismatch_is_rejected():
    payload = build_settlement_payload(
        decision=Decision(
            decision="partial",
            payable_amount=Decimal("800.00"),
            reason_codes=["ROOM_RENT_LIMIT"],
            calculation_steps=[],
            policy_version="v1",
            policy_hash="hash",
        ),
    )

    class WrongDecisionClient:
        def complete(self, messages):
            return {
                "status": "ok",
                "response": {
                    "decision": "approve",
                    "payable_amount": "900.00",
                    "reason_codes": [],
                    "notice_en": "Approved for INR 900.00.",
                    "notice_hi": "स्वीकृत।",
                    "clause_explanations": [],
                },
            }

    result = hand_over_to_llm(payload, client=WrongDecisionClient())
    assert result["llm_result"] == {
        "status": "rejected",
        "error": "ADJUDICATION_FIELDS_MISMATCH",
    }


def test_notice_rejects_numbers_absent_from_adjudication():
    payload = build_settlement_payload(
        decision=Decision(
            decision="partial",
            payable_amount=Decimal("800.00"),
            reason_codes=["ROOM_RENT_LIMIT"],
            calculation_steps=[],
            policy_version="v1",
            policy_hash="hash",
        ),
    )

    class HallucinatedAmountClient:
        def complete(self, messages):
            return {
                "status": "ok",
                "response": {
                    "decision": "partial",
                    "payable_amount": "800.00",
                    "reason_codes": ["ROOM_RENT_LIMIT"],
                    "notice_en": "Partial settlement: INR 801.00.",
                    "notice_hi": "आंशिक निपटान।",
                    "clause_explanations": [],
                },
            }

    result = hand_over_to_llm(payload, client=HallucinatedAmountClient())
    assert result["llm_result"] == {
        "status": "rejected",
        "error": "NOTICE_NUMBER_MISMATCH",
    }


def test_pymupdf_digital_pages_keep_line_provenance_and_skip_vision(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "digital.pdf"
    path.write_bytes(b"pdf fixture")
    text = (
        "This is a clean digital policy page with enough ordinary searchable text "
        "and many additional words to exceed the low text threshold."
    )

    class Page:
        rect = SimpleNamespace(width=612)

        def get_text(self, kind):
            if kind == "text":
                return text
            if kind == "dict":
                return {
                    "blocks": [
                        {
                            "lines": [
                                {
                                    "spans": [{"text": text}],
                                    "bbox": [50, 50, 500, 65],
                                }
                            ]
                        }
                    ]
                }
            if kind == "blocks":
                return [(50, 50, 500, 65, text)]
            return []

    class Document:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            return iter([Page()])

    monkeypatch.setitem(
        sys.modules, "pymupdf", SimpleNamespace(open=lambda _path: Document())
    )

    class NeverCalledExtractor:
        def extract_batch(self, pages):
            raise AssertionError("clean digital page was sent to Tier 2")

    result = run_ocr(path, tier2_extractor=NeverCalledExtractor())
    assert result.pages[0].method == "embedded_text"
    assert result.pages[0].line_provenance[0]["line"] == 1
    assert result.pages[0].line_provenance[0]["bbox"] is not None


def test_scanned_page_is_sent_to_bounded_vision_extractor(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"pdf fixture")

    class Pixmap:
        def tobytes(self, _format):
            return b"page image"

    class Page:
        rect = SimpleNamespace(width=612)

        def get_text(self, kind):
            return {"text": "", "dict": {"blocks": []}, "blocks": []}.get(kind)

        def get_pixmap(self, **_kwargs):
            return Pixmap()

    class Document:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            return iter([Page()])

    monkeypatch.setitem(
        sys.modules, "pymupdf", SimpleNamespace(open=lambda _path: Document())
    )
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)

    unavailable = run_ocr(path)
    assert unavailable.pages[0].method == "tier2_unavailable"
    assert unavailable.pages[0].text == ""

    class FakeVisionExtractor:
        def __init__(self):
            self.calls = []

        def extract_batch(self, pages):
            self.calls.append(pages)
            return {
                page.page_number: {
                    "patient_name": "Asha Rao",
                    "admission_date": None,
                    "discharge_date": None,
                    "diagnosis": None,
                    "total_billed": "500.00",
                    "line_items": [
                        {
                            "description": "Room Rent",
                            "amount": "500.00",
                            "line_number": 1,
                        }
                    ],
                }
                for page in pages
            }

    extractor = FakeVisionExtractor()
    result = run_ocr(path, tier2_extractor=extractor)
    assert len(extractor.calls) == 1
    assert len(extractor.calls[0]) == 1
    assert result.pages[0].method == "gpt-4.1-mini-vision"
    assert "Grand Total: 500.00" in result.pages[0].text
    assert "Room Rent Rs. 500.00" in result.pages[0].text
