from __future__ import annotations

import os
import re
from datetime import date
from decimal import Decimal
from typing import Any

from copilot import database
from copilot.llm_handoff import LLMClient, hand_over_to_llm
from copilot.models import AdjudicationPayload, ClaimFacts, Decision, EVAL_FLAGS
from copilot.pipeline import extract_facts
from copilot.plan_rules import adjudicate_plan, plan_for_name
from copilot.policy import policy_for_number
from copilot.rules import adjudicate
from copilot.structured import extract_claim


def _ocr_norm_policy(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.upper().replace("O", "0").replace("I", "1").replace("L", "1")
    return re.sub(r"[^A-Z0-9]", "", s)


def _bill_fingerprint(hospital: str | None, bill_no: str | None) -> str | None:
    if not bill_no:
        return None
    h = re.sub(r"[^a-z]", "", (hospital or "").casefold())
    b = re.sub(r"[^a-z0-9]", "", bill_no.casefold())
    if not b:
        return None
    return f"{h}|{b}"


def _record_bill_fingerprints(claim_id: str, bills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cross_hits: list[dict[str, Any]] = []
    db = database.connect()
    try:
        for bill in bills:
            fp = _bill_fingerprint(bill.get("hospital"), bill.get("bill_no"))
            if not fp:
                continue
            others = db.execute(
                "SELECT claim_id, bill_no FROM bill_fingerprints WHERE fingerprint = ? AND claim_id != ?",
                (fp, claim_id),
            ).fetchall()
            for row in others:
                cross_hits.append({"other_claim_id": row["claim_id"], "bill_no": row["bill_no"], "fingerprint": fp})
            db.execute(
                """INSERT OR IGNORE INTO bill_fingerprints(claim_id, fingerprint, bill_no, created_at)
                   VALUES (?, ?, ?, ?)""",
                (claim_id, fp, bill.get("bill_no"), database.utcnow()),
            )
        db.commit()
    finally:
        db.close()
    return cross_hits


def _collect_duplicate_hashes(claim_id: str, hashes: list[str]) -> list[dict[str, Any]]:
    if not hashes:
        return []
    db = database.connect()
    try:
        rows = db.execute(
            f"""SELECT claim_id, sha256, filename FROM stored_files
                WHERE claim_id != ? AND sha256 IN ({','.join('?' for _ in hashes)})""",
            (claim_id, *hashes),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


def apply_core_policy(facts: ClaimFacts, policy_number: str) -> dict[str, Any] | None:
    """Merge cached core policy master data into facts without making network calls."""
    db = database.connect()
    try:
        row = db.execute(
            "SELECT * FROM core_policies WHERE policy_number = ?",
            (policy_number,),
        ).fetchone()
    finally:
        db.close()
    if not row:
        return None
    cp = dict(row)
    ctx = facts.policy_context
    sources = ctx.setdefault("sources", {})
    if cp["lookup_status"] == "not_found":
        facts.reason_codes.append("POLICY_NOT_FOUND_IN_CORE")
        return cp
    if cp.get("policy_status") and str(cp["policy_status"]).upper() != "ACTIVE":
        facts.reason_codes.append("POLICY_INACTIVE_IN_CORE")
    if cp.get("start_date"):
        ctx["policy_start_date"] = cp["start_date"]
        sources["policy_start_date"] = "core"
    for field_name, core_col in (
        ("plan_name", "plan_name"),
        ("member_name", "member_name"),
        ("member_dob", "member_dob"),
        ("sum_insured", "sum_insured"),
    ):
        core_val = cp.get(core_col)
        card_val = ctx.get(field_name)
        if not card_val and core_val:
            ctx[field_name] = core_val
            sources[field_name] = "core"
            code = f"POLICY_CONTEXT_UNAVAILABLE:{field_name}"
            if code in facts.reason_codes:
                facts.reason_codes.remove(code)
        elif card_val and core_val and str(card_val).strip().casefold() != str(core_val).strip().casefold():
            facts.reason_codes.append(f"CORE_POLICY_MISMATCH:{field_name}")

    adm = facts.fields.get("admission_date")
    if adm and adm.value:
        try:
            adm_dt = date.fromisoformat(str(adm.value))
            if cp.get("start_date") and adm_dt < date.fromisoformat(str(cp["start_date"])):
                facts.reason_codes.append("ADMISSION_BEFORE_POLICY_START")
            if cp.get("end_date") and adm_dt > date.fromisoformat(str(cp["end_date"])):
                facts.reason_codes.append("ADMISSION_AFTER_POLICY_END")
        except ValueError:
            pass
    return cp


def _date_flags(fields: dict[str, Any], bills: list[dict[str, Any]], file_ids: list[str]) -> list[dict[str, Any]]:
    adm = fields.get("admission_date", {}).get("value")
    dis = fields.get("discharge_date", {}).get("value")
    out: list[dict[str, Any]] = []
    if adm and dis:
        try:
            s = date.fromisoformat(str(adm))
            e = date.fromisoformat(str(dis))
            if e < s or s > date.today() or e > date.today() or (e - s).days > 365:
                out.append({
                    "check_id": "impossible_dates",
                    "severity": "review",
                    "summary": f"Dates look impossible: admission {adm}, discharge {dis}.",
                    "compared_values": {"admission_date": adm, "discharge_date": dis},
                    "affected_pages": file_ids,
                    "status": "open",
                })
            for b in bills:
                bd = b.get("bill_date")
                if bd:
                    try:
                        b_dt = date.fromisoformat(str(bd))
                        if b_dt < e:
                            out.append({
                                "check_id": "impossible_dates",
                                "severity": "review",
                                "summary": f"Bill date {bd} is before discharge date {dis}.",
                                "compared_values": {"bill_date": bd, "discharge_date": dis},
                                "affected_pages": [b.get("file_id")],
                                "status": "open",
                            })
                    except ValueError:
                        pass
        except ValueError:
            pass
    return out


def extract_claim_facts(
    documents: list[dict[str, Any]],
    hashes: list[str],
) -> tuple[ClaimFacts, dict[str, Any], list[str]]:
    if os.getenv("EXTRACTOR", "structured").strip().casefold() == "legacy":
        return extract_facts(documents, hashes)
    return extract_claim(documents, hashes)


def evaluate_extracted_claim(
    claim_id: str,
    policy_number: str,
    documents: list[dict[str, Any]],
    hashes: list[str],
    facts: ClaimFacts,
    details: dict[str, Any],
    reasons: list[str],
    files: list[dict[str, Any]] | None = None,
    record_fingerprints: bool = True,
    load_core_policy: bool = True,
    llm_client: LLMClient | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Decision]:
    core_policy = apply_core_policy(facts, policy_number) if load_core_policy else None
    if core_policy is not None:
        details["core_policy"] = core_policy

    flags: list[dict[str, Any]] = []
    file_ids = [str(d.get("file_id") or "") for d in documents]

    # Name / age mismatch
    for mismatch in details.get("cross_document_findings", []):
        if mismatch["kind"] in {"patient_name", "age"}:
            flags.append({
                "check_id": "name_age_mismatch",
                "severity": "review",
                "summary": f"{mismatch['kind'].replace('_', ' ').title()} differs across documents: {', '.join(mismatch['compared_values'])}.",
                "compared_values": {"field": mismatch["kind"], "values": mismatch["compared_values"]},
                "affected_pages": file_ids,
                "status": "open",
            })

    # Duplicate bills (within claim, across claims, exact sha256)
    dup_within = details.get("duplicate_bills_within_claim") or []
    dup_hashes = _collect_duplicate_hashes(claim_id, hashes) if record_fingerprints else []
    cross_fps = (
        _record_bill_fingerprints(claim_id, details.get("bills") or [])
        if record_fingerprints
        else []
    )
    if dup_within:
        flags.append({
            "check_id": "duplicate_bill",
            "severity": "review",
            "summary": f"Repeated bill copy within this claim ({', '.join(dup_within)}).",
            "compared_values": {"within_claim": dup_within},
            "affected_pages": file_ids,
            "status": "open",
        })
        if "DUPLICATE_BILL" not in facts.reason_codes:
            facts.reason_codes.append("DUPLICATE_BILL")
    if dup_hashes or cross_fps:
        flags.append({
            "check_id": "duplicate_bill",
            "severity": "review",
            "summary": "Bill matches another claim in the system.",
            "compared_values": {"sha256_matches": dup_hashes, "fingerprint_matches": cross_fps},
            "affected_pages": file_ids,
            "status": "open",
        })
        if "DUPLICATE_BILL_ACROSS_CLAIMS" not in facts.reason_codes:
            facts.reason_codes.append("DUPLICATE_BILL_ACROSS_CLAIMS")

    # Total mismatch
    if "TOTAL_MISMATCH" in reasons:
        flags.append({
            "check_id": "total_mismatch",
            "severity": "review",
            "summary": "Stated bill total differs from the sum of line items.",
            "compared_values": details.get("total_checks") or [],
            "affected_pages": file_ids,
            "status": "open",
        })

    # Impossible dates
    date_flags = _date_flags(details["fields"], details.get("bills") or [], file_ids)
    flags.extend(date_flags)
    if date_flags and "IMPOSSIBLE_DATES" not in facts.reason_codes:
        facts.reason_codes.append("IMPOSSIBLE_DATES")

    # Quality / possible tampering
    q_sigs = details.get("quality_signals") or []
    if q_sigs:
        flags.append({
            "check_id": "possible_tampering",
            "severity": "quality",
            "summary": f"{len(q_sigs)} low-confidence or inferred amount(s) detected.",
            "compared_values": q_sigs,
            "affected_pages": file_ids,
            "status": "open",
        })

    # Policy number check vs card
    card_pol = facts.policy_context.get("card_policy_number")
    if card_pol and _ocr_norm_policy(card_pol) != _ocr_norm_policy(policy_number):
        if "POLICY_NUMBER_MISMATCH" not in facts.reason_codes:
            facts.reason_codes.append("POLICY_NUMBER_MISMATCH")

    # Plan resolution
    plan_def = plan_for_name(facts.policy_context.get("plan_name"))
    if plan_def is not None:
        decision = adjudicate_plan(facts, plan_def)
        details["policy"] = {
            "plan": plan_def.plan,
            "plan_name": facts.policy_context.get("plan_name"),
            "version": decision.policy_version,
            "sha256": decision.policy_hash,
            "unresolved_rules": list(plan_def.unresolved_rules),
            "citations": [c.as_dict() for c in plan_def.citations],
        }
        citations = [c.as_dict() for c in plan_def.citations]
    else:
        policy = policy_for_number(policy_number)
        decision = adjudicate(facts, policy)
        details["policy"] = {
            "policy_number": policy.policy_number,
            "plan": None,
            "plan_name": facts.policy_context.get("plan_name"),
            "version": decision.policy_version,
            "sha256": decision.policy_hash,
            "unresolved_rules": list(policy.unresolved_rules),
            "citations": [c.as_dict() for c in policy.citations],
        }
        citations = [c.as_dict() for c in policy.citations]

    details["flags"] = flags
    details["reason_codes"] = decision.reason_codes
    details["calculation_steps"] = [
        {
            "rule_id": step.rule_id,
            "line_description": step.line_description,
            "inputs": {k: str(v) for k, v in step.inputs.items()},
            "output": str(step.output),
            "clause_ref": step.clause_ref,
        }
        for step in decision.calculation_steps
    ]
    if files is not None:
        details["files"] = files

    result_fields = {
        key: details["fields"].get(key, {}).get("value")
        for key in ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed")
    }
    if result_fields["total_billed"] is not None:
        result_fields["total_billed"] = Decimal(str(result_fields["total_billed"]))

    used_sections = {
        step.clause_ref["section"]
        for step in decision.calculation_steps
        if step.clause_ref and step.clause_ref.get("section")
    }
    filtered_citations = (
        [c for c in citations if c.get("section") in used_sections]
        if used_sections
        else citations
    )

    fraud_flags = sorted({f["check_id"] for f in flags if f["check_id"] in EVAL_FLAGS})
    result = {
        "decision": decision.decision,
        "payable_amount": decision.payable_amount,
        "fields": result_fields,
        "fraud_flags": fraud_flags,
    }
    adjudication_payload = AdjudicationPayload.from_decision(
        decision,
        fraud_flags=fraud_flags,
        citations=filtered_citations,
    )
    details["adjudication_payload"] = adjudication_payload.as_dict()
    details["llm_handoff"] = hand_over_to_llm(
        adjudication_payload,
        client=llm_client,
    )
    return result, details, decision


def evaluate_claim(
    claim_id: str,
    policy_number: str,
    documents: list[dict[str, Any]],
    hashes: list[str],
    files: list[dict[str, Any]] | None = None,
    record_fingerprints: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], Decision]:
    facts, details, reasons = extract_claim_facts(documents, hashes)
    return evaluate_extracted_claim(
        claim_id,
        policy_number,
        documents,
        hashes,
        facts,
        details,
        reasons,
        files=files,
        record_fingerprints=record_fingerprints,
    )
