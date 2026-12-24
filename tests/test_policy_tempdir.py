from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from copilot.policy import policy_for_number


VALID_YAML = """
policy_number: TEMP-1
version: v1
coverage_clause:
  document: policy.pdf
  page: 1
  section: "2.1"
  quote: "In-patient treatment is covered."
room_rent:
  limit_per_day: "1000.00"
  proportional_deduction: true
  linked_charge_groups: [room, nursing]
  clause_ref:
    document: policy.pdf
    page: 1
    section: "4.1"
    quote: "Room rent is payable up to INR 1,000 per day."
copay:
  percent: "10"
  clause_ref:
    document: policy.pdf
    page: 1
    section: "6.1"
    quote: "A co-payment of 10% applies."
exclusions: []
sub_limits: []
waiting_periods: []
"""

CLAUSES = [
    {
        "document": "policy.pdf",
        "page": 1,
        "section": "2.1",
        "quote": "In-patient treatment is covered.",
    },
    {
        "document": "policy.pdf",
        "page": 1,
        "section": "4.1",
        "quote": "Room rent is payable up to INR 1,000 per day.",
    },
    {
        "document": "policy.pdf",
        "page": 1,
        "section": "6.1",
        "quote": "A co-payment of 10% applies.",
    },
]


def _write_policy(tmp_path: Path, yaml_text: str = VALID_YAML, with_clauses: bool = True) -> Path:
    profile = tmp_path / "temp" / "v1"
    profile.mkdir(parents=True)
    rules = profile / "rules.yaml"
    rules.write_text(yaml_text, encoding="utf-8")
    if with_clauses:
        (profile / "clauses.json").write_text(json.dumps(CLAUSES), encoding="utf-8")
    return rules


def test_unmapped_policy_stays_unresolved():
    with patch.object(Path, "glob", return_value=[]):
        loaded = policy_for_number("NO-SUCH-POLICY")
    assert "policy_mapping" in loaded.unresolved_rules
    assert loaded.version == "unmapped"
    assert loaded.coverage_clause is None


def test_tempdir_policy_loads_cited_decimal_terms(tmp_path):
    rules = _write_policy(tmp_path)
    with patch.object(Path, "glob", return_value=[rules]):
        loaded = policy_for_number("TEMP-1")
    assert loaded.version == "v1"
    assert str(loaded.room_rent_limit_per_day) == "1000.00"
    assert str(loaded.copay_percent) == "10"
    assert loaded.unresolved_rules == ()
    assert len(loaded.source_sha256) == 64


def test_missing_clause_index_is_unresolved(tmp_path):
    rules = _write_policy(tmp_path, with_clauses=False)
    with patch.object(Path, "glob", return_value=[rules]):
        loaded = policy_for_number("TEMP-1")
    assert "CLAUSE_INDEX_MISSING" in loaded.unresolved_rules


def test_unsupported_top_level_field_is_flagged(tmp_path):
    rules = _write_policy(tmp_path, yaml_text=VALID_YAML + "\nmystery_field: true\n")
    with patch.object(Path, "glob", return_value=[rules]):
        loaded = policy_for_number("TEMP-1")
    assert "unsupported_policy_fields" in loaded.unresolved_rules
