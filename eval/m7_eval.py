from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from copilot.models import BillLine, ClaimFacts, FieldValue
from copilot.plan_rules import adjudicate_plan, load_plan, load_plan_for_date


def _facts(case: dict[str, Any]) -> ClaimFacts:
    lines = [
        BillLine(
            str(line["description"]),
            Decimal(str(line["amount"])),
            str(line["category"]),
        )
        for line in case["lines"]
    ]
    context = {
        "policy_start_date": "2020-01-01",
        "sum_insured": case.get("sum_insured", "500000"),
        "member_age": case.get("age"),
        "network_status": case.get("network"),
        "claim_type": case["claim_type"],
        "hospital": "Evaluation Hospital",
    }
    if case.get("room_rate") is not None:
        context["room_rate_per_day"] = case["room_rate"]
        context["room_rate_source"] = "stated"
    return ClaimFacts(
        fields={
            "admission_date": FieldValue(case["admission"], "evaluation", 1.0, None),
            "discharge_date": FieldValue(case["discharge"], "evaluation", 1.0, None),
            "diagnosis": FieldValue(case.get("diagnosis", "Dialysis"), "evaluation", 1.0, None),
        },
        lines=lines,
        policy_context=context,
    )


CASES: list[dict[str, Any]] = [
    {
        "id": "M7-DAYCARE-ROOM",
        "plan": "smart",
        "admission": "2027-01-02",
        "discharge": "2027-01-02",
        "claim_type": "daycare",
        "age": 55,
        "network": True,
        "sum_insured": "100000",
        "room_rate": "5000",
        "lines": [
            {"description": "Room rent", "amount": "10000", "category": "room"},
            {"description": "Nursing", "amount": "10000", "category": "nursing"},
        ],
        "expected_after": "20000.00",
    },
    {
        "id": "M7-NETWORK-SENIOR",
        "plan": "senior",
        "admission": "2027-02-02",
        "discharge": "2027-02-04",
        "claim_type": "inpatient",
        "age": 70,
        "network": False,
        "lines": [{"description": "Treatment", "amount": "50000", "category": "diagnostics"}],
        "expected_after": "35000.00",
    },
    {
        "id": "M7-DAYCARE-NETWORK-SMART",
        "plan": "smart",
        "admission": "2027-03-01",
        "discharge": "2027-03-01",
        "claim_type": "daycare",
        "age": 65,
        "network": False,
        "lines": [{"description": "Dialysis", "amount": "50000", "category": "diagnostics"}],
        "expected_after": "37500.00",
    },
    {
        "id": "M7-CUTOFF-2026-12-31",
        "plan": "senior",
        "admission": "2026-12-31",
        "discharge": "2026-12-31",
        "claim_type": "daycare",
        "age": 70,
        "network": False,
        "lines": [{"description": "Dialysis", "amount": "50000", "category": "diagnostics"}],
        "expected_after": "40000.00",
    },
    {
        "id": "M7-CUTOFF-2027-01-01",
        "plan": "senior",
        "admission": "2027-01-01",
        "discharge": "2027-01-01",
        "claim_type": "daycare",
        "age": 70,
        "network": False,
        "lines": [{"description": "Dialysis", "amount": "50000", "category": "diagnostics"}],
        "expected_after": "35000.00",
    },
]


def run_m7_eval() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    passed = 0
    for case in CASES:
        legacy = load_plan(case["plan"])
        selected = load_plan_for_date(case["plan"], case["admission"])
        if legacy is None or selected is None:
            raise RuntimeError(f"policy version unavailable for {case['id']}")
        facts = _facts(case)
        before = adjudicate_plan(facts, legacy)
        after = adjudicate_plan(facts, selected)
        expected = Decimal(case["expected_after"])
        ok = after.payable_amount == expected
        passed += int(ok)
        rows.append({
            "case_id": case["id"],
            "plan": case["plan"],
            "admission_date": case["admission"],
            "rules_before": f"{legacy.plan}/{legacy.version}",
            "payable_before": str(before.payable_amount) if before.payable_amount is not None else None,
            "rules_after": f"{selected.plan}/{selected.version}",
            "payable_after": str(after.payable_amount) if after.payable_amount is not None else None,
            "expected_after": str(expected),
            "passed": ok,
            "before_reasons": before.reason_codes,
            "after_reasons": after.reason_codes,
        })
    return {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "case_count": len(rows),
        "passed": passed,
        "failed": len(rows) - passed,
        "cases": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the deterministic M7 policy change cases.")
    parser.add_argument("--out", type=Path, default=Path("eval/reports/m7-cases.json"))
    args = parser.parse_args()
    report = run_m7_eval()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"M7 cases: {report['passed']}/{report['case_count']} passed; report={args.out}")
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
