from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from copilot import database
from copilot import soap
from copilot.llm_handoff import LLMClient, hand_over_to_llm
from copilot.models import AdjudicationPayload, ClaimFacts, Decision, EVAL_FLAGS
from copilot.pipeline import extract_facts
from copilot.plan_rules import adjudicate_plan, plan_for_name
from copilot.policy import policy_for_number
from copilot.rules import adjudicate
from copilot.structured import extract_claim, parse_date, parse_money, age_on
from copilot.tracing import claim_span
from copilot.validators import run_validators


def _ocr_norm_policy(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.upper().replace("O", "0").replace("I", "1").replace("S", "5").replace("L", "1")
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


def apply_core_policy(facts: ClaimFacts, policy_number: str, claim_id: str | None = None) -> dict[str, Any] | None:
    """Merge cached core policy master data into facts without making network calls."""
    policy_number = str(policy_number).strip().upper()
    soap.lookup_policy_cached(policy_number, claim_id=claim_id)
    db = database.connect()
    try:
        row = db.execute(
            "SELECT * FROM core_policies WHERE upper(trim(policy_number)) = ?",
            (policy_number,),
        ).fetchone()
    finally:
        db.close()
    if not row:
        return None
    cp = dict(row)
    if claim_id:
        fetched_at = datetime.fromisoformat(cp["fetched_at"]) if cp.get("fetched_at") else None
        age_seconds = max(0, int((datetime.now(timezone.utc) - fetched_at).total_seconds())) if fetched_at else -1
        with claim_span("claim.policy.core_record", claim_id, attributes={
            "policy.lookup_status": str(cp.get("lookup_status") or "unknown"),
            "policy.simulated": bool(cp.get("simulated")),
            "policy.cache_age_seconds": age_seconds,
            "soap.correlation_id": str(cp.get("correlation_id") or ""),
            **({"error.code": str(cp["error_code"])} if cp.get("error_code") else {}),
        }):
            pass
    ctx = facts.policy_context
    sources = ctx.setdefault("sources", {})
    if cp["lookup_status"] == "not_found":
        facts.reason_codes.append("POLICY_NOT_FOUND_IN_CORE")
        return cp
    if cp["lookup_status"] == "error":
        facts.reason_codes.append("CORE_POLICY_LOOKUP_PENDING")
        return cp
    # The SOAP sandbox GetPolicy contract does not expose a status field. Treat
    # an omitted status as unavailable metadata; only an explicit non-active
    # value is a blocking signal.
    if cp.get("policy_status") and str(cp["policy_status"]).strip().upper() != "ACTIVE":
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
        equal = False
        if card_val and core_val:
            if field_name in {"plan_name", "member_name"}:
                def folded(v: Any) -> str:
                    import unicodedata
                    s = "".join(c for c in unicodedata.normalize("NFKD", str(v)) if not unicodedata.combining(c)).casefold()
                    s = s.replace("rn", "m").replace("0", "o").replace("1", "l").replace("i", "l")
                    return re.sub(r"[^a-z]", "", s)
                a, b = folded(card_val), folded(core_val)
                if field_name == "plan_name":
                    aliases = {
                        "smart": ("smart", "smarth health"),
                        "family": ("family", "family floater"),
                        "senior": ("senior", "senior care"),
                    }
                    def plan_key(value: str) -> str | None:
                        for key, tokens in aliases.items():
                            if any(folded(token) in value for token in tokens):
                                return key
                        return None
                    equal = a == b or (plan_key(a) is not None and plan_key(a) == plan_key(b))
                else:
                    equal = a == b or _edit_distance(a, b) <= 1
            elif field_name == "sum_insured":
                card_amount, core_amount = parse_money(str(card_val)), parse_money(str(core_val))
                equal = card_amount is not None and core_amount is not None and card_amount == core_amount
            elif field_name == "member_dob":
                card_dob, core_dob = parse_date(str(card_val)), parse_date(str(core_val))
                equal = card_dob is not None and core_dob is not None and card_dob == core_dob
        if not card_val and core_val:
            ctx[field_name] = core_val
            sources[field_name] = "core"
            code = f"POLICY_CONTEXT_UNAVAILABLE:{field_name}"
            if code in facts.reason_codes:
                facts.reason_codes.remove(code)
        elif card_val and core_val:
            sources[field_name] = "card" if equal else "core"
            if not equal:
                ctx[field_name] = core_val
                ctx.setdefault("compared_values", {})[field_name] = {"card": card_val, "core": core_val}
                facts.reason_codes.append(f"CORE_POLICY_MISMATCH:{field_name}")
        elif card_val:
            sources[field_name] = "card"

    sources["policy_number"] = "core"
    card_number = ctx.get("card_policy_number")
    if card_number:
        fold = lambda v: re.sub(r"[^A-Z0-9]", "", str(v).upper().replace("O", "0").replace("I", "1").replace("S", "5"))
        if fold(card_number) != fold(policy_number):
            facts.reason_codes.append("CORE_POLICY_MISMATCH:policy_number")
            ctx.setdefault("compared_values", {})["policy_number"] = {"card": card_number, "core": policy_number}

    ctx["simulated_core"] = bool(cp.get("simulated"))
    if cp.get("member_gender"):
        ctx["member_gender"] = cp["member_gender"]
        sources["member_gender"] = "core"
    if cp.get("member_age") is not None and not ctx.get("member_age"):
        try:
            ctx["member_age"] = int(cp["member_age"])
            sources["member_age"] = "core"
        except (TypeError, ValueError):
            pass
    if ctx.get("member_dob") and facts.fields.get("admission_date"):
        ctx["member_age"] = age_on(str(ctx["member_dob"]), str(facts.fields["admission_date"].value or ""))
    for context_field in ("member_name", "member_dob", "sum_insured", "plan_name"):
        if ctx.get(context_field):
            facts.reason_codes[:] = [r for r in facts.reason_codes if r != f"POLICY_CONTEXT_UNAVAILABLE:{context_field}"]
    if ctx.get("member_age") is not None:
        facts.reason_codes[:] = [r for r in facts.reason_codes if r != "POLICY_CONTEXT_UNAVAILABLE:copay_age"]
    if ctx.get("sum_insured"):
        admission = facts.fields.get("admission_date")
        available = _available_sum_insured(
            policy_number,
            str(cp.get("start_date") or ""),
            ctx["sum_insured"],
            admission_date=str(admission.value) if admission and admission.value else None,
            claim_id=claim_id,
        )
        if available is None:
            facts.reason_codes.append("SUM_INSURED_BALANCE_UNVERIFIED")
        else:
            ctx["available_sum_insured"] = str(available)
            facts.reason_codes[:] = [r for r in facts.reason_codes if r != "SUM_INSURED_BALANCE_UNVERIFIED"]
        facts.reason_codes[:] = [r for r in facts.reason_codes if r != "POLICY_CONTEXT_UNAVAILABLE:sum_insured"]
    if ctx.get("plan_name"):
        facts.reason_codes[:] = [r for r in facts.reason_codes if r != "POLICY_CONTEXT_UNAVAILABLE:plan_name"]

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


def _edit_distance(a: str, b: str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1): current.append(min(current[-1] + 1, previous[j] + 1, previous[j-1] + (ca != cb)))
        previous = current
    return previous[-1]


def _anniversary(start: date, year: int) -> date:
    try:
        return start.replace(year=year)
    except ValueError:
        return start.replace(year=year, day=28)


def _available_sum_insured(
    policy_number: str,
    start_date: str,
    sum_insured: Any,
    *,
    admission_date: str | None = None,
    claim_id: str | None = None,
    db: Any | None = None,
) -> Decimal | None:
    total = parse_money(str(sum_insured)) or Decimal("0")
    try:
        start = date.fromisoformat(start_date)
        admitted = date.fromisoformat(str(admission_date or ""))
    except ValueError:
        return None
    year_start = _anniversary(start, admitted.year)
    if year_start > admitted:
        year_start = _anniversary(start, admitted.year - 1)
    year_end = _anniversary(start, year_start.year + 1)
    owns_db = db is None
    db = db or database.connect()
    try:
        rows = db.execute(
            """SELECT s.payable_amount, s.status, s.core_status, c.result_json, c.details_json
               FROM soap_submissions s JOIN claims c ON c.claim_id=s.claim_id
               WHERE upper(trim(c.policy_number))=? AND c.claim_id != ?
                 AND s.status IN ('pending','accepted','failed')
                 AND lower(s.decision) IN ('approve','partial')""",
            (policy_number, claim_id or ""),
        ).fetchall()
    finally:
        if owns_db:
            db.close()
    used = Decimal("0")
    for row in rows:
        if row["status"] == "accepted" and str(row["core_status"] or "").upper() == "REJECTED":
            continue
        result = json.loads(row["result_json"] or "{}")
        details = json.loads(row["details_json"] or "{}")
        fields = result.get("fields") or details.get("fields") or {}
        other_admission = fields.get("admission_date")
        if isinstance(other_admission, dict):
            other_admission = other_admission.get("value")
        try:
            other_date = date.fromisoformat(str(other_admission))
        except (TypeError, ValueError):
            return None
        if year_start <= other_date < year_end:
            used += parse_money(row["payable_amount"]) or Decimal("0")
    return max(Decimal("0"), total - used)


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


def _claim_type_from_evidence(facts: ClaimFacts, documents: list[dict[str, Any]]) -> tuple[str, str]:
    for document in documents:
        if str(document.get("classification") or "").casefold() not in {"discharge", "discharge_summary"}:
            continue
        pages = document.get("pages") or []
        text = "\n".join(str(page[1]) for page in pages if isinstance(page, (list, tuple)) and len(page) > 1)
        if re.search(r"\bday[\s-]+care\b", text, re.IGNORECASE):
            return "daycare", "discharge_summary"
    admission = facts.fields.get("admission_date")
    discharge = facts.fields.get("discharge_date")
    if admission and discharge and admission.value and discharge.value:
        try:
            if date.fromisoformat(str(admission.value)) == date.fromisoformat(str(discharge.value)):
                return "daycare", "same_day_admission_discharge"
        except ValueError:
            pass
    return "inpatient", "default"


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
    network_status: bool | None = None,
    network_status_source: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Decision]:
    run_validators(details, [page for document in documents for page in (
        {"file_id": document.get("file_id"), "page_type": document.get("classification"), "page": n}
        for n, _ in document.get("pages", []))])
    core_policy = apply_core_policy(facts, policy_number, claim_id=claim_id) if load_core_policy else None
    if core_policy is not None:
        details["core_policy"] = core_policy
    elif load_core_policy:
        facts.reason_codes.append("CORE_POLICY_LOOKUP_PENDING")
    if load_core_policy:
        claim_row = database.claim_record(claim_id)
        if claim_row:
            facts.policy_context["claim_created_at"] = claim_row.get("created_at")
    claim_type, claim_type_source = _claim_type_from_evidence(facts, documents)
    facts.policy_context["claim_type"] = claim_type
    facts.policy_context["claim_type_source"] = claim_type_source
    admission_field = facts.fields.get("admission_date")
    facts.policy_context["admission_date"] = admission_field.value if admission_field else None
    facts.policy_context["network_status"] = network_status
    facts.policy_context["network_status_source"] = network_status_source
    if network_status is not None:
        facts.policy_context.setdefault("sources", {})["network_status"] = network_status_source or "intake"
    classifications = {str(d.get("classification", "")).casefold() for d in documents}
    required_doc_types = {"bill": "final_bill", "discharge": "discharge_summary", "prescription": "prescription", "lab_report": "investigation_report"}
    missing_docs = [kind for doc_type, kind in required_doc_types.items() if doc_type not in classifications]
    if not ({"policy_card", "id"} & classifications): missing_docs.append("member_id")
    details["missing_documents"] = missing_docs
    facts.reason_codes.extend(f"MISSING_DOCUMENT:{name}" for name in missing_docs)
    if load_core_policy:
        for field_name in ("plan_name", "sum_insured"):
            if not facts.policy_context.get(field_name):
                facts.reason_codes.append(f"POLICY_CONTEXT_UNAVAILABLE:{field_name}")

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
    dup_conflicts = details.get("duplicate_bill_conflicts") or []
    dup_hashes = _collect_duplicate_hashes(claim_id, hashes) if record_fingerprints else []
    cross_fps = (
        _record_bill_fingerprints(claim_id, details.get("bills") or [])
        if record_fingerprints
        else []
    )
    if dup_within or dup_conflicts:
        flags.append({
            "check_id": "duplicate_bill",
            "severity": "review",
            "summary": (
                f"Repeated identical bill copy within this claim ({', '.join(dup_within)}); counted once."
                if dup_within and not dup_conflicts
                else f"Bill copies with the same identifier differ within this claim ({', '.join(dup_conflicts)})."
            ),
            "compared_values": {"within_claim": dup_within, "conflicts": dup_conflicts},
            "affected_pages": file_ids,
            "status": "open",
        })
        if "DUPLICATE_BILL" not in facts.reason_codes:
            facts.reason_codes.append("DUPLICATE_BILL")
        if dup_conflicts and "DUPLICATE_BILL_CONFLICT" not in facts.reason_codes:
            facts.reason_codes.append("DUPLICATE_BILL_CONFLICT")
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
            "check_id": "extraction_quality",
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
    admission_value = facts.fields.get("admission_date").value if facts.fields.get("admission_date") else None
    try:
        admission_date = date.fromisoformat(str(admission_value)) if admission_value else None
    except ValueError:
        admission_date = None
    plan_hint = plan_for_name(facts.policy_context.get("plan_name"))
    plan_def = (
        plan_for_name(facts.policy_context.get("plan_name"), admission_date=admission_date)
        if admission_date is not None
        else None
    )
    version_unresolved = plan_hint is not None and plan_def is None
    if version_unresolved:
        reason = "POLICY_VERSION_UNRESOLVED:admission_date"
        decision = Decision(
            decision="query",
            payable_amount=None,
            reason_codes=list(dict.fromkeys([
                *facts.reason_codes,
                *facts.evidence_conflicts,
                "CLAIM_TYPE_DAYCARE" if claim_type == "daycare" else "CLAIM_TYPE_INPATIENT",
                reason,
            ])),
            calculation_steps=[],
            policy_version=None,
            policy_hash=None,
        )
        details["policy"] = {
            "plan": plan_hint.plan,
            "plan_name": facts.policy_context.get("plan_name"),
            "version": None,
            "effective_from": None,
            "effective_to": None,
            "version_error": reason,
            "sha256": None,
            "unresolved_rules": [reason],
            "citations": [],
        }
        citations = []
    elif plan_def is not None:
        decision = adjudicate_plan(facts, plan_def)
        details["policy"] = {
            "plan": plan_def.plan,
            "plan_name": facts.policy_context.get("plan_name"),
            "version": decision.policy_version,
            "effective_from": plan_def.effective_from,
            "effective_to": plan_def.effective_to,
            "sha256": decision.policy_hash,
            "unresolved_rules": list(plan_def.unresolved_rules),
            "citations": [c.as_dict() for c in plan_def.citations],
        }
        citations = [c.as_dict() for c in plan_def.citations]
    elif not version_unresolved:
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

    claim_type_reason = "CLAIM_TYPE_DAYCARE" if claim_type == "daycare" else "CLAIM_TYPE_INPATIENT"
    if claim_type_reason not in decision.reason_codes:
        decision.reason_codes.append(claim_type_reason)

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
    details["page_quality"] = [
        {"file_id": document.get("file_id"), "page": item.get("page"),
         "score": item.get("score"), "band": item.get("band", "unscored"),
         "handling": "auto"}
        for document in documents for item in document.get("page_quality", [])
    ]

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
        "claim_type": claim_type,
    }
    adjudication_payload = AdjudicationPayload.from_decision(
        decision,
        fraud_flags=fraud_flags,
        citations=filtered_citations,
    )
    details["adjudication_payload"] = adjudication_payload.as_dict()
    with claim_span("claim.ai.notice_validation", claim_id) as span:
        details["llm_handoff"] = hand_over_to_llm(
            adjudication_payload,
            client=llm_client,
        )
        llm_result = details["llm_handoff"].get("llm_result") or {}
        correctness_status = (
            "passed" if llm_result.get("status") == "ok"
            else "failed" if llm_result.get("status") == "rejected"
            else "not_evaluated"
        )
        span.set_attribute("correctness.status", correctness_status)
        span.set_attribute("correctness.validator", "deterministic_adjudication_validator")
        span.set_attribute("correctness.checks.total", 5)
        if llm_result.get("status") == "ok":
            span.set_attribute("correctness.checks.passed", 5)
        elif llm_result.get("status") != "rejected":
            span.set_attribute("correctness.checks.run", 0)
        span.set_attribute("llm.status", str(llm_result.get("status") or "unknown"))
    return result, details, decision


def evaluate_claim(
    claim_id: str,
    policy_number: str,
    documents: list[dict[str, Any]],
    hashes: list[str],
    files: list[dict[str, Any]] | None = None,
    record_fingerprints: bool = True,
    network_status: bool | None = None,
    network_status_source: str | None = None,
    continue_from_intake: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], Decision]:
    with claim_span(
        "claim.analysis",
        claim_id,
        attributes={"claim.documents.count": len(documents)},
        continue_from_intake=continue_from_intake,
    ):
        with claim_span(
            "claim.fact_extraction",
            claim_id,
            attributes={"claim.documents.count": len(documents)},
        ) as span:
            facts, details, reasons = extract_claim_facts(documents, hashes)
            span.set_attribute("claim.fields.extracted", len(facts.fields))
            span.set_attribute("claim.extraction.issues", len(reasons))
        with claim_span("claim.deterministic_adjudication", claim_id) as span:
            result = evaluate_extracted_claim(
                claim_id,
                policy_number,
                documents,
                hashes,
                facts,
                details,
                reasons,
                files=files,
                record_fingerprints=record_fingerprints,
                network_status=network_status,
                network_status_source=network_status_source,
            )
            span.set_attribute("claim.decision", result[0].get("decision", "unknown"))
            span.set_attribute("claim.type", result[0].get("claim_type", "unknown"))
            if result[0].get("policy_version"):
                span.set_attribute("claim.policy.version", str(result[0]["policy_version"]))
            return result
