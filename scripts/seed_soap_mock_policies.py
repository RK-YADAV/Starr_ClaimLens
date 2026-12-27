"""Seed data/soap_mock_policies.json from policy cards already in the claims DB."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from copilot import database


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-dates", default=None)
    parser.add_argument("--out", default=str(ROOT / "data" / "soap_mock_policies.json"))
    args = parser.parse_args()

    start_dates = {}
    if args.start_dates and Path(args.start_dates).is_file():
        start_dates = json.loads(Path(args.start_dates).read_text(encoding="utf-8"))

    database.init_db()
    db = database.connect()
    try:
        rows = db.execute("SELECT policy_number, details_json FROM claims").fetchall()
    finally:
        db.close()

    policies: dict[str, dict] = {}
    for row in rows:
        pol = row["policy_number"]
        if pol in policies:
            continue
        details = json.loads(row["details_json"]) if row["details_json"] else {}
        ctx = details.get("policy_context") or {}
        policies[pol] = {
            "PolicyNumber": pol,
            "PlanName": ctx.get("plan_name"),
            "MemberName": ctx.get("member_name"),
            "MemberDob": ctx.get("member_dob"),
            "SumInsured": ctx.get("sum_insured"),
            "StartDate": start_dates.get(pol) or "",
            "Status": ctx.get("policy_status") or "",
        }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(policies, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {len(policies)} policies to {out_path}")


if __name__ == "__main__":
    main()
