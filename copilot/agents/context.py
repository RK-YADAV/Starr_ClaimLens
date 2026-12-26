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
        payload: dict[str, Any] = {
            "claim_id": self.claim_id,
            "summary": self.summary,
            "decision": self.decision,
            "next_steps": self.next_steps,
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
            chunk = len(json.dumps(data, ensure_ascii=False))
            if used + chunk <= budget_chars or key in intents:
                payload[key] = data
                used += chunk
            else:
                payload["omitted"][key] = len(data) if isinstance(data, list) else 1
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

    def add_fact(section: str, text: str, value: str | None = None, ref: str | None = None, aud: str = "both") -> None:
        nonlocal fid_n
        if audience == "claimant" and aud == "officer":
            return
        fid_n += 1
        facts.append(Fact(id=f"F{fid_n}", section=section, text=text, value=value, ref=ref, audience=aud))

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
        add_fact("summary", f"Patient {fields.get('patient_name') or 'unknown'} on policy {pol_no}.", aud="officer")
    add_fact(
        "summary",
        f"Plan {ctx.get('plan_name') or 'unmapped'}, sum insured {inr(ctx.get('sum_insured'))}, admitted {fields.get('admission_date') or 'unknown'} to {fields.get('discharge_date') or 'unknown'} for {fields.get('diagnosis') or 'unspecified'}.",
    )

    reason_codes = list(details.get("reason_codes") or [])
    decision_d: dict[str, Any] = {
        "decision": result.get("decision") or "query",
        "billed": fields.get("total_billed"),
        "payable": result.get("payable_amount"),
        "reason_labels": [sources.reason_label(c) for c in reason_codes],
        "open_items": len(nv.issues),
    }
    add_fact(
        "decision",
        f"Decision is {decision_d['decision']}; billed {inr(decision_d['billed'])}, payable {inr(decision_d['payable'])}.",
        value=str(decision_d["payable"] or ""),
    )

    wf_list = []
    for s in wf_steps:
        wf_list.append({"label": s.label, "amount": str(s.amount), "section": s.section, "quote": s.quote})
        add_fact("waterfall", f"{s.label}: {inr(s.amount)} {s.section}".strip(), value=str(s.amount), ref=s.section or None)

    lines_list = []
    for lr in l_rows:
        lines_list.append({
            "description": lr.description,
            "category": lr.category,
            "billed": str(lr.billed),
            "payable": str(lr.payable),
            "cut": str(lr.cut),
            "reasons": lr.reasons,
            "ocr_confidence": str(lr.ocr_confidence) if lr.ocr_confidence is not None else None,
            "ref": lr.ref,
        })
        add_fact("line", f"{lr.description}: billed {inr(lr.billed)}, payable {inr(lr.payable)}", value=str(lr.payable), ref=lr.ref or None)

    flags_list = []
    if audience == "officer":
        for fe in flags_ev:
            flags_list.append({"check_id": fe.check_id, "severity": fe.severity, "summary": fe.summary, "items": fe.items})
            add_fact("flag", fe.summary, aud="officer")
    else:
        for iss in nv.issues:
            txt = iss["claimant_hi"] if language == "hi" else iss["claimant_en"]
            flags_list.append({"request": txt})
            add_fact("flag", txt, aud="both")

    docs_list = []
    for f in (details.get("files") or []):
        docs_list.append({
            "filename": f.get("filename"),
            "classification": f.get("classification"),
            "page_count": f.get("page_count", 1),
        })
        add_fact("document", f"{f.get('filename')} ({f.get('classification')}, {f.get('page_count', 1)} page(s))", ref=str(f.get("filename") or ""))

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
        rules=nv.policy_rows,
        flags=flags_list,
        documents=docs_list,
        core=core_d,
        next_steps=next_steps,
        facts=facts,
    )
