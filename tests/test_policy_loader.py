from pathlib import Path
import unittest
from unittest.mock import patch

from copilot.policy import policy_for_number


YAML_POLICY = """
policy_number: P-1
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
  percent: "20"
  clause_ref:
    document: policy.pdf
    page: 1
    section: "6.1"
    quote: "A co-payment of 20% applies."
exclusions: []
sub_limits: []
waiting_periods: []
"""
CLAUSE_INDEX = """[
  {"document":"policy.pdf","page":1,"section":"2.1","quote":"In-patient treatment is covered."},
  {"document":"policy.pdf","page":1,"section":"4.1","quote":"Room rent is payable up to INR 1,000 per day."},
  {"document":"policy.pdf","page":1,"section":"6.1","quote":"A co-payment of 20% applies."}
]"""


class PolicyLoaderTests(unittest.TestCase):
    @patch.object(Path, "glob", return_value=[Path("profile/v1/rules.yaml")])
    @patch.object(Path, "read_text", side_effect=[YAML_POLICY, CLAUSE_INDEX])
    @patch.object(Path, "is_file", return_value=True)
    def test_loads_only_explicitly_mapped_cited_decimal_terms(self, _is_file, _read, _glob):
        policy = policy_for_number("P-1")
        self.assertEqual(policy.version, "v1")
        self.assertEqual(str(policy.room_rent_limit_per_day), "1000.00")
        self.assertEqual(str(policy.copay_percent), "20")
        self.assertEqual(policy.coverage_clause.section, "2.1")
        self.assertEqual(policy.source_sha256.__len__(), 64)
        self.assertEqual(policy.unresolved_rules, ())

    @patch.object(Path, "glob", return_value=[Path("profile/v1/rules.yaml")])
    @patch.object(Path, "read_text", return_value=YAML_POLICY.replace('"20"', "20.0"))
    def test_unquoted_float_money_fails_closed(self, _read, _glob):
        policy = policy_for_number("P-1")
        self.assertEqual(policy.unresolved_rules, ("POLICY_CONFIG_INVALID",))


if __name__ == "__main__":
    unittest.main()
