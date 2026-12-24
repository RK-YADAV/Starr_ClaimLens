from decimal import Decimal
import unittest

from copilot.main import _decimal_json_response
from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.rules import ClauseRef, PolicyRules, adjudicate


class DecimalJsonTests(unittest.TestCase):
    def test_decimal_is_encoded_as_json_number_without_float_conversion(self):
        response = _decimal_json_response(
            {"amount": Decimal("12.34"), "nested": {"total": Decimal("0.00")}}
        )
        self.assertIn(b'"amount": 12.34', response.body)
        self.assertIn(b'"total": 0.00', response.body)
        self.assertNotIn(b'"12.34"', response.body)

    def test_query_recommendation_can_keep_defensible_provisional_payable(self):
        facts = ClaimFacts(
            fields={
                "total_billed": FieldValue(Decimal("100.00"), "extracted", None, None)
            },
            lines=[BillLine("Covered service", Decimal("100.00"), "service")],
            reason_codes=["CONFLICTING_FIELD"],
        )
        policy = PolicyRules(
            "P1",
            "v1",
            "policy-hash",
            coverage_clause=ClauseRef(
                "policy.pdf", 1, "2.1", "In-patient treatment is covered."
            ),
        )
        decision = adjudicate(facts, policy)
        self.assertEqual(decision.decision, "query")
        self.assertEqual(decision.payable_amount, Decimal("100.00"))

        payload = {
            "status": "ready",
            "result": {
                "decision": decision.decision,
                "payable_amount": decision.payable_amount,
                "fields": {
                    "patient_name": None,
                    "admission_date": None,
                    "discharge_date": None,
                    "diagnosis": None,
                    "total_billed": Decimal("100.00"),
                },
                "fraud_flags": [],
            },
        }
        response = _decimal_json_response(payload)
        self.assertIn(b'"decision": "query"', response.body)
        self.assertIn(b'"payable_amount": 100.00', response.body)
        self.assertNotIn(b'"payable_amount": null', response.body)


if __name__ == "__main__":
    unittest.main()
