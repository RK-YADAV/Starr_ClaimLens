import json
from decimal import Decimal
from pathlib import Path

from eval.gold_pack import load_root_gold_pack


def test_synthetic_top_level_gold_set_and_index_convert_eval_only(tmp_path: Path):
    rows = [
        {
            "claim_id": "SYN-001",
            "decision": "approve",
            "payable_amount": "125.50",
            "patient_name": "Sample Person",
            "admission_date": "2026-01-01",
            "discharge_date": "2026-01-02",
            "diagnosis": "Sample diagnosis",
            "total_billed": "125.50",
            "policy_clauses": [],
        },
        {
            "claim_id": "SYN-002",
            "decision": "query",
            "payable_amount": "40.00",
            "patient_name": "Another Sample",
            "admission_date": "2026-02-01",
            "discharge_date": "2026-02-02",
            "diagnosis": "Sample condition",
            "total_billed": "50.00",
            "policy_clauses": [],
        },
    ]
    index_rows = []
    for row in rows:
        claim_id = row["claim_id"]
        claim_dir = tmp_path / "claims" / claim_id
        claim_dir.mkdir(parents=True)
        (claim_dir / "bill.pdf").write_bytes(b"%PDF-1.4 synthetic")
        index_rows.append(
            {
                "claim_id": claim_id,
                "policy_number": "SYNTHETIC-POLICY",
                "files": ["bill.pdf"],
            }
        )
    (tmp_path / "gold_set_20.json").write_text(json.dumps(rows), encoding="utf-8")
    (tmp_path / "claims_index.json").write_text(
        json.dumps(index_rows), encoding="utf-8"
    )

    claims = load_root_gold_pack(tmp_path)
    assert len(claims) == 2
    assert claims[0].claim_id == "SYN-001"
    assert claims[0].policy_number == "SYNTHETIC-POLICY"
    assert claims[0].fields["patient_name"] == "Sample Person"
    assert claims[1].claim_id == "SYN-002"
    assert claims[1].decision == "query"
    assert claims[1].payable_amount == Decimal("40.00")
    assert all(claim.expected_flags is None for claim in claims)
    assert all(claim.files for claim in claims)
