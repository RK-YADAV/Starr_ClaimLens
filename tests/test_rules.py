from decimal import Decimal
import unittest

from copilot.models import BillLine, ClaimFacts, Evidence, FieldValue
from copilot.rules import ClauseRef, PolicyRules, WaitingPeriod, adjudicate


def make_facts() -> ClaimFacts:
    return ClaimFacts(
        fields={
            "total_billed": FieldValue(Decimal("1000.00"), "extracted", 0.99, Evidence("f1", 1)),
            "diagnosis": FieldValue("Dengue fever", "extracted", 0.99, Evidence("f1", 1)),
        },
        lines=[
            BillLine("Room", Decimal("200.00"), "room", Evidence("f1", 1)),
            BillLine("Nursing", Decimal("100.00"), "nursing", Evidence("f1", 1)),
            BillLine("Medicine", Decimal("700.00"), "medicine", Evidence("f1", 1)),
        ],
    )


def clause(section: str) -> ClauseRef:
    return ClauseRef("policy.pdf", 1, section, f"Quoted clause {section}")


def coverage() -> ClauseRef:
    return clause("2.1")


class RuleEngineTests(unittest.TestCase):
    def test_room_rent_proportion_and_copay_use_decimal(self):
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=coverage(),
            room_rent_limit_per_day=Decimal("100"),
            room_rent_clause=clause("4.1"),
            linked_charge_groups=frozenset({"room", "nursing"}),
            copay_percent=Decimal("10"),
            copay_clause=clause("6.1"),
        )
        decision = adjudicate(make_facts(), policy)
        self.assertEqual(decision.decision, "partial")
        self.assertEqual(decision.payable_amount, Decimal("765.00"))
        self.assertIsInstance(decision.payable_amount, Decimal)
        self.assertTrue(all(isinstance(step.output, Decimal) for step in decision.calculation_steps))

    def test_exclusion_and_category_sub_limit_apply_in_order(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("500"), "extracted", .95, None),
                "diagnosis": FieldValue("Infection", "extracted", .95, None),
            },
            lines=[
                BillLine("Implant", Decimal("400"), "implant"),
                BillLine("Toiletries", Decimal("100"), "toiletries"),
            ],
        )
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=coverage(),
            exclusions={"toiletries": clause("5.1")},
            sub_limits={"implant": (Decimal("250"), clause("4.3"))},
        )
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.payable_amount, Decimal("250.00"))
        self.assertEqual(decision.decision, "partial")
        self.assertIn("sub_limit", [step.rule_id for step in decision.calculation_steps])
        self.assertIn("exclusion", [step.rule_id for step in decision.calculation_steps])

    def test_unmapped_policy_never_invents_a_payable_amount(self):
        policy = PolicyRules("unknown", "unmapped", "", unresolved_rules=("policy_mapping",))
        decision = adjudicate(make_facts(), policy)
        self.assertEqual(decision.decision, "query")
        self.assertIsNone(decision.payable_amount)

    def test_missing_lines_or_total_is_query(self):
        facts = ClaimFacts(fields={}, lines=[])
        policy = PolicyRules("P1", "v1", "hash", coverage_clause=coverage())
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.decision, "query")
        self.assertIsNone(decision.payable_amount)

    def test_waiting_period_uses_policy_context_and_citation(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("100"), "extracted", .95, None),
                "admission_date": FieldValue("2026-03-01", "extracted", .95, None),
                "diagnosis": FieldValue("Cataract", "extracted", .95, None),
            },
            lines=[BillLine("Surgery", Decimal("100"), "surgery")],
            policy_context={"policy_start_date": "2025-01-01"},
        )
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=coverage(),
            waiting_periods={
                "cataract": WaitingPeriod(clause("3.2"), months=24),
            },
        )
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.payable_amount, Decimal("0.00"))
        self.assertEqual(decision.decision, "reject")
        wait_step = next(step for step in decision.calculation_steps if step.rule_id == "waiting_period")
        self.assertEqual(wait_step.clause_ref["section"], "3.2")

    def test_conditional_copay_without_member_age_stays_query(self):
        policy = PolicyRules(
            "P1",
            "v1",
            "hash",
            coverage_clause=coverage(),
            copay_percent=Decimal("10"),
            copay_clause=clause("6.1"),
            copay_min_age=61,
        )
        decision = adjudicate(make_facts(), policy)
        self.assertEqual(decision.decision, "query")
        self.assertIsNone(decision.payable_amount)


if __name__ == "__main__":
    unittest.main()
