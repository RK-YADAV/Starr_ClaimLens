from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.gold_pack import GoldPackError, load_root_gold_pack


def _write_pack(
    root: Path,
    *,
    gold_rows: list | None = None,
    index_rows: list | None = None,
    create_file: bool = True,
) -> None:
    gold = gold_rows if gold_rows is not None else [
        {
            "claim_id": "CLM001",
            "decision": "query",
            "payable_amount": "10.00",
            "patient_name": "A",
            "admission_date": "2026-01-01",
            "discharge_date": "2026-01-02",
            "diagnosis": "Fever",
            "total_billed": "10.00",
            "policy_clauses": [],
        }
    ]
    index = index_rows if index_rows is not None else [
        {
            "claim_id": "CLM001",
            "policy_number": "P1",
            "files": ["scan.pdf"],
        }
    ]
    (root / "gold_set_20.json").write_text(json.dumps(gold), encoding="utf-8")
    (root / "claims_index.json").write_text(json.dumps(index), encoding="utf-8")
    claim_dir = root / "claims" / "CLM001"
    claim_dir.mkdir(parents=True, exist_ok=True)
    if create_file:
        (claim_dir / "scan.pdf").write_bytes(b"%PDF-1.4")


def test_missing_gold_or_index_raises(tmp_path):
    with pytest.raises(GoldPackError, match="gold_set_20.json not found"):
        load_root_gold_pack(tmp_path)

    (tmp_path / "gold_set_20.json").write_text("[]", encoding="utf-8")
    with pytest.raises(GoldPackError, match="claims_index.json not found"):
        load_root_gold_pack(tmp_path)


def test_duplicate_claim_id_and_invalid_decision(tmp_path):
    _write_pack(
        tmp_path,
        gold_rows=[
            {"claim_id": "CLM001", "decision": "query", "payable_amount": None},
            {"claim_id": "CLM001", "decision": "query", "payable_amount": None},
        ],
        create_file=True,
    )
    with pytest.raises(GoldPackError, match="duplicate claim_id"):
        load_root_gold_pack(tmp_path)

    _write_pack(
        tmp_path,
        gold_rows=[
            {
                "claim_id": "CLM001",
                "decision": "settle",
                "payable_amount": "1.00",
            }
        ],
    )
    with pytest.raises(GoldPackError, match="invalid decision"):
        load_root_gold_pack(tmp_path)


def test_approve_without_payable_and_empty_files(tmp_path):
    _write_pack(
        tmp_path,
        gold_rows=[
            {
                "claim_id": "CLM001",
                "decision": "approve",
                "payable_amount": None,
            }
        ],
    )
    with pytest.raises(GoldPackError, match="requires payable_amount"):
        load_root_gold_pack(tmp_path)

    _write_pack(
        tmp_path,
        index_rows=[{"claim_id": "CLM001", "policy_number": "P1", "files": []}],
        create_file=False,
    )
    with pytest.raises(GoldPackError, match="no indexed files"):
        load_root_gold_pack(tmp_path)


def test_unsupported_extension_and_path_escape(tmp_path):
    _write_pack(
        tmp_path,
        index_rows=[
            {
                "claim_id": "CLM001",
                "policy_number": "P1",
                "files": ["notes.txt"],
            }
        ],
        create_file=False,
    )
    (tmp_path / "claims" / "CLM001" / "notes.txt").write_text("x", encoding="utf-8")
    with pytest.raises(GoldPackError, match="unsupported"):
        load_root_gold_pack(tmp_path)

    _write_pack(
        tmp_path,
        index_rows=[
            {
                "claim_id": "CLM001",
                "policy_number": "P1",
                "files": ["../escape.pdf"],
            }
        ],
        create_file=False,
    )
    (tmp_path / "claims" / "escape.pdf").write_bytes(b"%PDF-1.4")
    with pytest.raises(GoldPackError, match="escapes claim folder"):
        load_root_gold_pack(tmp_path)


def test_valid_minimal_pack_loads(tmp_path):
    _write_pack(tmp_path)
    claims = load_root_gold_pack(tmp_path)
    assert len(claims) == 1
    assert claims[0].claim_id == "CLM001"
    assert claims[0].decision == "query"
