from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from eval.gold_pack import GoldClaim
from eval import run_eval
from eval.run_eval import _submit_and_poll, run_evaluation
from eval.scoring import decision_metrics, fraud_metrics, payable_metrics, score_fields


def _gold_claim(
    claim_id: str = "C1",
    decision: str = "query",
    payable: Decimal | None = Decimal("100.00"),
    flags: frozenset[str] | None = None,
) -> GoldClaim:
    return GoldClaim(
        claim_id=claim_id,
        policy_number="P-1",
        files=(Path("bill one.pdf"),),
        decision=decision,
        payable_amount=payable,
        fields={
            "patient_name": "Geeta Menon",
            "admission_date": "2026-01-03",
            "discharge_date": "2026-01-04",
            "diagnosis": "Dengue fever",
            "total_billed": Decimal("100.00"),
        },
        reason=None,
        policy_clauses=(),
        expected_flags=flags,
    )


def test_scoring_handles_flat_gold_fields_query_amount_and_optional_flags():
    claim = _gold_claim()
    predictions = {
        "C1": {
            "decision": "query",
            "payable_amount": "99.00",
            "fields": {
                "patient_name": "Geeta Menon",
                "admission_date": "03/01/2026",
                "discharge_date": "2026-01-04",
                "diagnosis": "Dengue fever",
                "total_billed": "100.00",
            },
            "fraud_flags": ["total_mismatch"],
        }
    }
    fields = score_fields([claim], predictions)
    assert fields["patient_name"]["f1"] == 1
    assert fields["admission_date"]["f1"] == 1
    assert fields["total_billed"]["f1"] == 1
    assert decision_metrics([claim], predictions)["accuracy"] == 1
    payable = payable_metrics([claim], predictions)
    assert payable["per_claim"][0]["absolute_error"] == "1.00"
    assert payable["per_claim"][0]["percentage_error"] == "1.0000"
    assert fraud_metrics([claim], predictions)["available"] is False


def test_fraud_metrics_score_only_claims_with_gold_labels():
    claim = _gold_claim(flags=frozenset({"duplicate_bill"}))
    result = fraud_metrics(
        [claim],
        {"C1": {"fraud_flags": ["duplicate_bill", "total_mismatch"]}},
    )
    assert result["available"] is True
    assert result["by_flag"]["duplicate_bill"]["tp"] == 1
    assert result["by_flag"]["total_mismatch"]["fp"] == 1


def test_missing_decision_is_counted_as_incorrect():
    result = decision_metrics([_gold_claim()], {})
    assert result["scored"] == 1
    assert result["correct"] == 0
    assert result["unavailable"] == 1
    assert result["accuracy"] == 0
    assert result["confusion_expected_by_predicted"]["query"]["unavailable"] == 1


def test_eval_runner_uses_only_intake_and_returned_status_url(tmp_path, monkeypatch):
    root = tmp_path
    (root / "claims" / "C1").mkdir(parents=True)
    (root / "claims" / "C1" / "bill one.pdf").write_bytes(b"%PDF-1.4")
    (root / "claims_index.json").write_text(
        json.dumps(
            [{"claim_id": "C1", "policy_number": "P-1", "files": ["bill one.pdf"]}]
        ),
        encoding="utf-8",
    )
    (root / "gold_set_20.json").write_text(
        json.dumps(
            [
                {
                    "claim_id": "C1",
                    "decision": "query",
                    "payable_amount": 100,
                    "reason": "review",
                    "policy_clauses": ["7.4"],
                    "patient_name": "Geeta Menon",
                    "admission_date": "2026-01-03",
                    "discharge_date": "2026-01-04",
                    "diagnosis": "Dengue fever",
                    "total_billed": 100,
                }
            ]
        ),
        encoding="utf-8",
    )
    calls: list[tuple[str, str, dict | None]] = []
    status_url = "http://127.0.0.1:8000/api/eval/claims/EVAL-run1-C1/status"

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, str(request.url), body))
        if request.method == "POST":
            assert request.url.path == "/api/eval/claims"
            assert body == {
                "claim_id": "EVAL-run1-C1",
                "policy_number": "P-1",
                "files": ["http://127.0.0.1:8765/C1/bill%20one.pdf"],
                "network": True,
            }
            return httpx.Response(202, json={"status_url": status_url})
        assert str(request.url) == status_url
        return httpx.Response(
            200,
            json={
                "status": "ready",
                "result": {
                    "decision": "query",
                    "payable_amount": 100,
                    "fields": {
                        "patient_name": "Geeta Menon",
                        "admission_date": "2026-01-03",
                        "discharge_date": "2026-01-04",
                        "diagnosis": "Dengue fever",
                        "total_billed": 100,
                    },
                    "fraud_flags": [],
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setenv("LLM_MODE", "disabled")
    report = run_evaluation(
        root,
        "http://127.0.0.1:8000",
        "http://127.0.0.1:8765",
        "run1",
        poll_interval=0,
        timeout_seconds=2,
        client=client,
    )
    client.close()
    assert [call[0] for call in calls] == ["POST", "GET"]
    assert report["metrics"]["outcomes"]["ready"] == 1
    assert report["metrics"]["decision_accuracy"]["accuracy"] == 1
    assert report["metrics"]["payable_error"]["per_claim"][0]["absolute_error"] == "0.00"
    assert report["metrics"]["fraud_flags"]["available"] is False
    assert report["metrics"]["cost"]["per_claim"]["C1"]["estimated_total"] is None


def test_runner_rejects_status_url_origin_change():
    from eval.run_eval import _validate_status_url

    with pytest.raises(ValueError):
        _validate_status_url(
            "http://127.0.0.2:8000/api/eval/claims/C1/status",
            "http://127.0.0.1:8000",
            "C1",
        )


def test_submit_poll_rejects_extra_response_keys():
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                202,
                json={
                    "status_url": "http://127.0.0.1:8000/api/eval/claims/C1/status",
                    "result": {},
                },
            )
        )
    )
    try:
        with pytest.raises(RuntimeError, match="intake_response_contract_invalid"):
            _submit_and_poll(
                client,
                "http://127.0.0.1:8000",
                "http://127.0.0.1:8765",
                _gold_claim(),
                "C1",
                poll_interval=0,
                timeout_seconds=1,
            )
    finally:
        client.close()


def test_cli_writes_report_to_requested_output(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pack"
    root.mkdir()
    report_path = tmp_path / "reports" / "eval.json"
    monkeypatch.setattr(
        run_eval,
        "run_evaluation",
        lambda **_kwargs: {
            "schema_version": 1,
            "metrics": {
                "decision_accuracy": {"accuracy": 1.0},
                "payable_error": {"scored": 1},
                "outcomes": {"ready": 1, "failed": 0, "timeout": 0, "request_error": 0},
            },
        },
    )
    result = run_eval.main(
        [
            "--root",
            str(root),
            "--api-base-url",
            "http://127.0.0.1:8000",
            "--files-base-url",
            "http://127.0.0.1:8765",
            "--out",
            str(report_path),
            "--run-id",
            "cli-test",
        ]
    )
    assert result == 0
    written = json.loads(report_path.read_text(encoding="utf-8"))
    assert written["schema_version"] == 1
    assert "Evaluation report:" in capsys.readouterr().out
