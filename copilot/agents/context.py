from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from copilot import database
from copilot.agents import grounding, sources
from copilot.narrative import inr


@dataclass(frozen=True)
class Fact:
    id: str
    section: str
    text: str
    value: str | None = None
    ref: str | None = None
    audience: str = "both"
    file_id: str | None = None
    page: int | None = None
    section_id: str | None = None


@dataclass(frozen=True)
class ClaimContext:
    claim_id: str
    audience: str
    language: str
    summary: dict[str, Any]
    decision: dict[str, Any]
    waterfall: list[dict[str, Any]]
    lines: list[dict[str, Any]]
    rules: list[dict[str, Any]]
    flags: list[dict[str, Any]]
    documents: list[dict[str, Any]]
    core: dict[str, Any]
    next_steps: list[str]
    facts: list[Fact] = field(default_factory=list)

    def allowed_tokens(self) -> set[str]:
        toks: set[str] = set()
        for f in self.facts:
            toks.update(grounding.normalise_tokens(f.text))
            if f.value:
                toks.update(grounding.normalise_tokens(f.value))
            if f.ref:
                toks.update(grounding.normalise_tokens(f.ref))
        return toks

    def fact(self, fid: str) -> Fact | None:
        return next((f for f in self.facts if f.id == fid), None)

    def pack(self, intents: set[str], budget_chars: int = 12000) -> dict[str, Any]:
        intent_sections = {
            "decision": {"waterfall", "flags", "rules"},
            "explain_all": {"waterfall", "lines", "rules", "flags", "documents", "core"},
            "room": {"waterfall", "lines", "rules"},
            "copay": {"waterfall", "rules"},
            "sublimit": {"waterfall", "rules"},
            "nonpayable": {"waterfall", "lines", "rules"},
            "waiting": {"waterfall", "rules", "flags"},
            "duplicate": {"flags", "documents"},
            "identity": {"flags", "documents"},
            "dates": {"flags", "documents"},
            "arithmetic": {"waterfall", "lines", "flags"},
            "documents": {"documents", "flags"},
            "clause": {"rules", "waterfall"},
            "core": {"core"},
            "notice": {"waterfall", "rules", "flags"},
            "lines": {"lines"},
            "next": {"flags"},
        }
        selected = set().union(*(intent_sections.get(intent, set()) for intent in intents))
        safe_summary = {
            key: value
            for key, value in self.summary.items()
            if key not in {"member", "hospital", "diagnosis", "procedure", "age"}
        }
        payload: dict[str, Any] = {
            "claim_id": self.claim_id,
            "summary": safe_summary,
            "decision": self.decision,
            "flags_count": len(self.flags),
            "omitted": {},
        }
        used = len(json.dumps(payload, ensure_ascii=False))
        for key, data in (
            ("waterfall", self.waterfall),
            ("flags", self.flags),
            ("lines", self.lines),
            ("rules", self.rules),
            ("documents", self.documents),
            ("core", self.core),
        ):
            if key not in selected:
                continue
            if isinstance(data, list):
                kept = []
                omitted = 0
                for item in data:
                    chunk = len(json.dumps(item, ensure_ascii=False))
                    if used + chunk <= budget_chars:
                        kept.append(item)
                        used += chunk
                    else:
                        omitted += 1
                payload[key] = kept
                if omitted:
                    payload["omitted"][key] = omitted
            else:
                chunk = len(json.dumps(data, ensure_ascii=False))
                if used + chunk <= budget_chars:
                    payload[key] = data
                    used += chunk
                else:
                    payload["omitted"][key] = 1

        fact_sections = {
            "lines": "line",
            "rules": "rule",
            "flags": "flag",
            "documents": "document",
        }
        selected_fact_sections = {
            fact_sections.get(section, section) for section in selected
        } | {"decision", "claim"}
        compact_facts = [
            {
                "id": fact.id,
                "section": fact.section,
                "text": fact.text,
                "value": fact.value,
                "ref": fact.ref,
                "file_id": fact.file_id,
                "page": fact.page,
                "section_id": fact.section_id,
            }
            for fact in self.facts
            if fact.section in selected_fact_sections
            and not (fact.audience == "officer" and fact.section == "identity")
        ]
        facts_kept = []
        omitted_facts = 0
        for fact in compact_facts:
            chunk = len(json.dumps(fact, ensure_ascii=False))
            if used + chunk <= budget_chars:
                facts_kept.append(fact)
                used += chunk
            else:
                omitted_facts += 1
        payload["facts"] = facts_kept
        if omitted_facts:
            payload["omitted"]["facts"] = omitted_facts
        return payload


def build_claim_context(
    claim_id: str,
    *,
    audience: str = "officer",
    language: str = "en",
) -> ClaimContext:
    row = database.claim_record(claim_id)
    if not row:
        raise ValueError(f"claim_not_found:{claim_id}")
    result = json.loads(row["result_json"]) if row.get("result_json") else {}
    details = json.loads(row["details_json"]) if row.get("details_json") else {}
    pol_no = str(row["policy_number"])

    fields = result.get("fields") or {}
    ctx = details.get("policy_context") or {}
    nv = sources.narrative_view(claim_id, pol_no, result, details)
    files_by_id = {str(f.get("file_id") or ""): f for f in (details.get("files") or [])}
    wf_steps = sources.waterfall(details, result)
    l_rows = sources.line_rows(details)
    flags_ev = [sources.flag_evidence(f, files_by_id) for f in (details.get("flags") or [])]

    facts: list[Fact] = []
    fid_n = 0

    def add_fact(
        section: str,
        text: str,
        value: str | None = None,
        ref: str | None = None,
        aud: str = "both",
        file_id: str | None = None,
        page: int | None = None,
        section_id: str | None = None,
    ) -> str:
        nonlocal fid_n
        if audience == "claimant" and aud == "officer":
            return ""
        fid_n += 1
        fid = f"F{fid_n}"
        facts.append(
            Fact(
                id=fid,
                section=section,
                text=text,
                value=value,
                ref=ref,
                audience=aud,
                file_id=file_id,
                page=page,
                section_id=section_id,
            )
        )
        return fid

    summary: dict[str, Any] = {
        "plan": ctx.get("plan_name"),
        "sum_insured": ctx.get("sum_insured"),
        "age": ctx.get("member_age"),
        "hospital": ctx.get("hospital"),
        "admission_date": fields.get("admission_date"),
        "discharge_date": fields.get("discharge_date"),
        "diagnosis": fields.get("diagnosis"),
        "procedure": ctx.get("procedure"),
        "accident": bool(ctx.get("accident")),
    }
    if audience == "officer":
        summary["member"] = fields.get("patient_name")
        summary["policy_number"] = pol_no
        add_fact("summary", f"Policy number {pol_no}.", aud="officer")
    add_fact("claim", f"Claim ID {claim_id}.", value=claim_id)
    add_fact(
        "summary",
        f"Plan {ctx.get('plan_name') or 'unmapped'}, sum insured {inr(ctx.get('sum_insured'))}, admitted {fields.get('admission_date') or 'unknown'} to {fields.get('discharge_date') or 'unknown'} for {fields.get('diagnosis') or 'unspecified'}.",
    )

    reason_codes = list(details.get("reason_codes") or [])
    decision_d: dict[str, Any] = {
        "decision": result.get("decision") or "query",
        "billed": fields.get("total_billed"),
        "payable": result.get("payable_amount"),
        "reason_codes": reason_codes,
        "reason_labels": [sources.reason_label(c) for c in reason_codes],
        "open_items": len(nv.issues),
    }
    add_fact(
        "decision",
        f"Decision is {decision_d['decision']}; billed {inr(decision_d['billed'])}, payable {inr(decision_d['payable'])}, with {decision_d['open_items']} open items. Reason codes: {', '.join(reason_codes) or 'none'}.",
        value=str(decision_d["payable"] or ""),
    )

    wf_list = []
    for s in wf_steps:
        fid = add_fact(
            "waterfall",
            f"{s.label}: {inr(s.amount)} {s.section}".strip(),
            value=str(s.amount),
            ref=s.section or None,
            section_id=s.section or None,
        )
        wf_list.append({
            "label": s.label,
            "amount": str(s.amount),
            "section": s.section,
            "quote": s.quote,
            "fact_id": fid,
        })

    lines_list = []
    for lr in l_rows:
        reason_text = "; ".join(str(reason.get("label") or reason.get("rule_id") or "") for reason in lr.reasons)
        fact_id = add_fact(
            "line",
            f"{lr.description}: billed {inr(lr.billed)}, payable {inr(lr.payable)}"
            + (f"; reason: {reason_text}" if reason_text else ""),
            value=f"{lr.billed} {lr.payable} {lr.cut}",
            ref=lr.ref or None,
            file_id=lr.file_id,
            page=lr.page,
        )
        lines_list.append({
            "description": lr.description,
            "category": lr.category,
            "billed": str(lr.billed),
            "payable": str(lr.payable),
            "cut": str(lr.cut),
            "reasons": lr.reasons,
            "ocr_confidence": str(lr.ocr_confidence) if lr.ocr_confidence is not None else None,
            "ref": lr.ref,
            "file_id": lr.file_id,
            "page": lr.page,
            "fact_id": fact_id,
        })

    rules_list = []
    for rule in nv.policy_rows:
        rule = dict(rule)
        rule_fact_id = add_fact(
            "rule",
            f"{rule.get('label')}: {rule.get('detail')} {rule.get('section') or ''}",
            value=str(rule.get("detail") or ""),
            ref=str(rule.get("ref") or "") or None,
            page=rule.get("page"),
            section_id=str(rule.get("section") or "") or None,
        )
        rule["fact_id"] = rule_fact_id
        rules_list.append(rule)

    flags_list = []
    if audience == "officer":
        for fe in flags_ev:
            fid = add_fact("flag", fe.summary, aud="officer")
            flags_list.append({"check_id": fe.check_id, "severity": fe.severity, "summary": fe.summary, "items": fe.items, "fact_id": fid})
    else:
        for iss in nv.issues:
            txt = iss["claimant_hi"] if language == "hi" else iss["claimant_en"]
            fid = add_fact("flag", txt, aud="both")
            flags_list.append({"request": txt, "fact_id": fid})

    docs_list = []
    for f in (details.get("files") or []):
        docs_list.append({
            "filename": f.get("filename"),
            "classification": f.get("classification"),
            "page_count": f.get("page_count", 1),
            "file_id": f.get("file_id"),
        })
        doc_fid = add_fact(
            "document",
            f"{f.get('filename')} ({f.get('classification')}, {f.get('page_count', 1)} page(s))",
            ref=str(f.get("filename") or ""),
            file_id=str(f.get("file_id") or "") or None,
            page=1,
        )
        docs_list[-1]["fact_id"] = doc_fid

    core_p = details.get("core_policy") or {}
    core_d = {"status": core_p.get("lookup_status") or "not_synced", "start_date": core_p.get("start_date"), "end_date": core_p.get("end_date"), "simulated": bool(core_p.get("simulated"))}
    add_fact("core", f"Core policy status: {core_d['status']}.", ref=f"core:{pol_no}" if audience == "officer" else None)

    next_steps = [i["next_step"] for i in nv.issues if i.get("next_step")] or nv.executive["next_steps"]
    for ns in next_steps:
        add_fact("next_step", ns)

    return ClaimContext(
        claim_id=claim_id,
        audience=audience,
        language=language,
        summary=summary,
        decision=decision_d,
        waterfall=wf_list,
        lines=lines_list,
        rules=rules_list,
        flags=flags_list,
        documents=docs_list,
        core=core_d,
        next_steps=next_steps,
        facts=facts,
    )
