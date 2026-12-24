from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


DECISIONS = {"approve", "partial", "reject", "query"}
GOLD_FIELDS = (
    "patient_name",
    "admission_date",
    "discharge_date",
    "diagnosis",
    "total_billed",
)
SUPPORTED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}


class GoldPackError(ValueError):
    pass


@dataclass(frozen=True)
class GoldClaim:
    claim_id: str
    policy_number: str
    files: tuple[Path, ...]
    decision: str
    payable_amount: Decimal | None
    fields: dict[str, Any]
    reason: str | None
    policy_clauses: tuple[str, ...]
    expected_flags: frozenset[str] | None = None


def load_root_gold_pack(root: Path) -> list[GoldClaim]:
    """Convert repository-root gold_set_20.json plus claims_index.json for eval only."""
    root = root.resolve()
    gold_path = root / "gold_set_20.json"
    index_path = root / "claims_index.json"
    if not gold_path.is_file():
        raise GoldPackError("gold_set_20.json not found at pack root")
    if not index_path.is_file():
        raise GoldPackError("claims_index.json not found at pack root")
    try:
        gold_rows = json.loads(gold_path.read_text(encoding="utf-8"))
        index_rows = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GoldPackError("gold/index JSON could not be read") from exc
    if not isinstance(gold_rows, list):
        raise GoldPackError("gold_set_20.json must contain a top-level list")
    if not isinstance(index_rows, list):
        raise GoldPackError("claims_index.json must contain a top-level list")

    index: dict[str, dict[str, Any]] = {}
    for row in index_rows:
        if not isinstance(row, dict):
            raise GoldPackError("claims index entries must be objects")
        claim_id = str(row.get("claim_id", "")).strip()
        if not claim_id or claim_id in index:
            raise GoldPackError("claims index has missing or duplicate claim_id")
        if not row.get("policy_number") or not isinstance(row.get("files"), list):
            raise GoldPackError(f"claims index entry {claim_id} has invalid fields")
        index[claim_id] = row

    converted: list[GoldClaim] = []
    seen: set[str] = set()
    for position, row in enumerate(gold_rows):
        if not isinstance(row, dict):
            raise GoldPackError(f"gold entry {position} must be an object")
        claim_id = str(row.get("claim_id", "")).strip()
        if not claim_id or claim_id in seen:
            raise GoldPackError(f"gold entry {position} has missing or duplicate claim_id")
        seen.add(claim_id)
        if claim_id not in index:
            raise GoldPackError(f"gold claim {claim_id} has no claims_index entry")
        decision = row.get("decision")
        if decision not in DECISIONS:
            raise GoldPackError(f"gold claim {claim_id} has invalid decision")

        raw_payable = row.get("payable_amount")
        try:
            payable = Decimal(str(raw_payable)) if raw_payable is not None else None
        except (InvalidOperation, ValueError) as exc:
            raise GoldPackError(f"gold claim {claim_id} has invalid payable_amount") from exc
        if payable is not None and (not payable.is_finite() or payable < 0):
            raise GoldPackError(f"gold claim {claim_id} has invalid payable_amount")
        if decision in {"approve", "partial", "reject"} and payable is None:
            raise GoldPackError(f"gold claim {claim_id} requires payable_amount")
        # Query amounts are preserved as supplied; the gold pack includes numeric values.

        entry = index[claim_id]
        files: list[Path] = []
        for filename in entry["files"]:
            if not isinstance(filename, str):
                raise GoldPackError(f"claims index file for {claim_id} must be a string")
            candidate = (root / "claims" / claim_id / filename).resolve()
            claim_root = (root / "claims" / claim_id).resolve()
            if claim_root not in candidate.parents or not candidate.is_file():
                raise GoldPackError(f"claim {claim_id} file missing or escapes claim folder")
            if candidate.suffix.casefold() not in SUPPORTED_EXTENSIONS:
                raise GoldPackError(f"claim {claim_id} file type is unsupported")
            files.append(candidate)
        if not files:
            raise GoldPackError(f"gold claim {claim_id} has no indexed files")

        fields = {name: row.get(name) for name in GOLD_FIELDS}
        clauses = row.get("policy_clauses", [])
        if not isinstance(clauses, list):
            raise GoldPackError(f"gold claim {claim_id} policy_clauses must be a list")
        raw_flags = row.get("fraud_flags")
        if raw_flags is not None and (
            not isinstance(raw_flags, list)
            or any(not isinstance(flag, str) for flag in raw_flags)
        ):
            raise GoldPackError(f"gold claim {claim_id} fraud_flags must be a list")
        converted.append(
            GoldClaim(
                claim_id=claim_id,
                policy_number=str(entry["policy_number"]),
                files=tuple(files),
                decision=decision,
                payable_amount=payable,
                fields=fields,
                reason=row.get("reason"),
                policy_clauses=tuple(str(item) for item in clauses),
                expected_flags=(
                    frozenset(raw_flags) if raw_flags is not None else None
                ),
            )
        )
    return converted
