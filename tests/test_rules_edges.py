from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.rules import ClauseRef, PolicyRules, WaitingPeriod, _add_months, adjudicate


def clause(section: str) -> ClauseRef:
    return ClauseRef("policy.pdf", 1, section, f"Quoted clause {section}")


class RuleEdgeTests(unittest.TestCase):
    def test_full_approve_when_payable_matches_billed_lines(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("150.00"), "extracted", None, None),
                "diagnosis": FieldValue("Infection", "extracted", None, None),
            },
            lines=[
                BillLine("Room", Decimal("100.00"), "room"),
                BillLine("Medicine", Decimal("50.00"), "medicine"),
            ],
        )
        policy = PolicyRules("P1", "v1", "hash", coverage_clause=clause("2.1"))
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.decision, "approve")
        self.assertEqual(decision.payable_amount, Decimal("150.00"))

    def test_copay_applies_only_when_member_age_meets_minimum(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("100.00"), "extracted", None, None),
                "diagnosis": FieldValue("Infection", "extracted", None, None),
            },
            lines=[BillLine("Service", Decimal("100.00"), "service")],
            policy_context={"member_age": 65},
        )
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=clause("2.1"),
            copay_percent=Decimal("20"),
            copay_clause=clause("6.1"),
            copay_min_age=61,
        )
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.decision, "partial")
        self.assertEqual(decision.payable_amount, Decimal("80.00"))

        young = ClaimFacts(
            fields=facts.fields,
            lines=facts.lines,
            policy_context={"member_age": 40},
        )
        young_decision = adjudicate(young, policy)
        self.assertEqual(young_decision.decision, "approve")
        self.assertEqual(young_decision.payable_amount, Decimal("100.00"))

    def test_add_months_clamps_month_end(self):
        self.assertEqual(_add_months(date(2024, 1, 31), 1), date(2024, 2, 29))
        self.assertEqual(_add_months(date(2025, 1, 31), 1), date(2025, 2, 28))
        self.assertEqual(_add_months(date(2025, 1, 15), 0), date(2025, 1, 15))

    def test_waiting_period_without_policy_start_stays_query(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("100"), "extracted", None, None),
                "admission_date": FieldValue("2026-03-01", "extracted", None, None),
                "diagnosis": FieldValue("Cataract", "extracted", None, None),
            },
            lines=[BillLine("Surgery", Decimal("100"), "surgery")],
        )
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=clause("2.1"),
            waiting_periods={"cataract": WaitingPeriod(clause("3.2"), months=24)},
        )
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.decision, "query")
        self.assertIsNone(decision.payable_amount)
        self.assertTrue(
            any("waiting_period" in code for code in decision.reason_codes)
        )


if __name__ == "__main__":
    unittest.main()
