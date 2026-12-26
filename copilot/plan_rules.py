from __future__ import annotations

import hashlib
import json
import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import yaml

from copilot.models import CalculationStep, ClaimFacts, Decision
from copilot.rules import ClauseRef

CENT = Decimal("0.01")
POLICIES_ROOT = Path(__file__).resolve().parent.parent / "policies"


def _add_months(value: date, months: int) -> date:
    if not months:
        return value
    idx = value.month - 1 + months
    year = value.year + idx // 12
    month = idx % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))


def _letters_only(text: str | None) -> str:
    return re.sub(r"[^a-z]", "", (text or "").casefold())


@dataclass(frozen=True)
class PlanDefinition:
    plan: str
    version: str
    source_sha256: str
    plan_names: tuple[str, ...]
    coverage_clause: ClauseRef | None
    room_normal_limit_per_day: Decimal | None
    room_icu_limit_per_day: Decimal | None
    room_normal_percent_si: Decimal | None
    room_icu_percent_si: Decimal | None
    linked_charge_groups: frozenset[str]
    room_clause: ClauseRef | None
    proportion_clause: ClauseRef | None
    cataract_cap_per_eye: Decimal | None
    cataract_clause: ClauseRef | None
    copay_percent: Decimal
    copay_min_age: int | None
    copay_clause: ClauseRef | None
    initial_waiting_days: int
    initial_waiting_clause: ClauseRef | None
    specific_waiting_months: int
    specific_waiting_diagnoses: tuple[str, ...]
    specific_waiting_clause: ClauseRef | None
    non_payable_keywords: tuple[str, ...]
    non_payable_clause: ClauseRef | None
    accident_keywords: tuple[str, ...]
    unresolved_rules: tuple[str, ...] = ()
    citations: tuple[ClauseRef, ...] = field(default_factory=tuple)


def _resolve_clause(clauses: list[dict[str, Any]], section: str | None, fallback_doc: str) -> ClauseRef | None:
    if not section:
        return None
    for item in clauses:
        if str(item.get("section", "")) == str(section):
            return ClauseRef(
                document=str(item.get("document") or fallback_doc),
                page=int(item.get("page") or 1),
                section=str(section),
                quote=str(item.get("quote") or ""),
            )
    return ClauseRef(document=fallback_doc, page=1, section=str(section), quote=f"Section {section}")


def load_plan(plan: str, root: Path | None = None) -> PlanDefinition | None:
    base = (root or POLICIES_ROOT) / plan / "v1"
    rules_path = base / "rules.yaml"
    if not rules_path.is_file():
        return None
    raw_text = rules_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text) or {}
    sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    clauses_path = base / "clauses.json"
    clauses: list[dict[str, Any]] = []
    doc_name = f"{plan}_policy_wording.pdf"
    if clauses_path.is_file():
        c_data = json.loads(clauses_path.read_text(encoding="utf-8"))
        clauses = list(c_data.get("clauses") or [])
        doc_name = str(c_data.get("document") or doc_name)

    rr = data.get("room_rent") or {}
    sl = (data.get("claim_sub_limits") or {}).get("cataract") or {}
    cp = data.get("copay") or {}
    wp = data.get("waiting_periods") or {}
    wp_init = wp.get("initial_30_days") or {}
    wp_spec = wp.get("specific_24_months") or {}
    np_cfg = data.get("non_payable_items") or {}

    cov_ref = _resolve_clause(clauses, data.get("coverage_clause"), doc_name)
    room_ref = _resolve_clause(clauses, rr.get("room_clause"), doc_name)
    prop_ref = _resolve_clause(clauses, rr.get("proportion_clause"), doc_name)
    cat_ref = _resolve_clause(clauses, sl.get("clause"), doc_name)
    copay_ref = _resolve_clause(clauses, cp.get("clause"), doc_name)
    wp_init_ref = _resolve_clause(clauses, wp_init.get("clause"), doc_name)
    wp_spec_ref = _resolve_clause(clauses, wp_spec.get("clause"), doc_name)
    np_ref = _resolve_clause(clauses, np_cfg.get("clause"), doc_name)

    all_refs = tuple(
        dict.fromkeys(
            r for r in (cov_ref, room_ref, prop_ref, cat_ref, copay_ref, wp_init_ref, wp_spec_ref, np_ref) if r is not None
        )
    )

    return PlanDefinition(
        plan=str(data.get("plan") or plan),
        version=str(data.get("version") or "v1"),
        source_sha256=sha,
        plan_names=tuple(str(n) for n in (data.get("plan_names") or [])),
        coverage_clause=cov_ref,
        room_normal_limit_per_day=Decimal(str(rr["normal_limit_per_day"])) if rr.get("normal_limit_per_day") is not None else None,
        room_icu_limit_per_day=Decimal(str(rr["icu_limit_per_day"])) if rr.get("icu_limit_per_day") is not None else None,
        room_normal_percent_si=Decimal(str(rr["normal_limit_percent_si"])) if rr.get("normal_limit_percent_si") is not None else None,
        room_icu_percent_si=Decimal(str(rr["icu_limit_percent_si"])) if rr.get("icu_limit_percent_si") is not None else None,
        linked_charge_groups=frozenset(str(g) for g in (rr.get("linked_charge_groups") or [])),
        room_clause=room_ref,
        proportion_clause=prop_ref,
        cataract_cap_per_eye=Decimal(str(sl["amount_per_eye"])) if sl.get("amount_per_eye") is not None else None,
        cataract_clause=cat_ref,
        copay_percent=Decimal(str(cp.get("percent", "0"))),
        copay_min_age=int(cp["min_age"]) if cp.get("min_age") is not None else None,
        copay_clause=copay_ref,
        initial_waiting_days=int(wp_init.get("days", 30)),
        initial_waiting_clause=wp_init_ref,
        specific_waiting_months=int(wp_spec.get("months", 24)),
        specific_waiting_diagnoses=tuple(str(d).casefold() for d in (wp_spec.get("diagnoses") or [])),
        specific_waiting_clause=wp_spec_ref,
        non_payable_keywords=tuple(str(k).casefold() for k in (np_cfg.get("keywords") or [])),
        non_payable_clause=np_ref,
        accident_keywords=tuple(str(k).casefold() for k in (data.get("accident_keywords") or [])),
        citations=all_refs,
    )


def plan_for_name(plan_name: str | None, root: Path | None = None) -> PlanDefinition | None:
    key = _letters_only(plan_name)
    if not key:
        return None
    for plan_id in ("smart", "family", "senior"):
        pdef = load_plan(plan_id, root=root)
        if pdef is None:
            continue
        for candidate in pdef.plan_names:
            ck = _letters_only(candidate)
            if ck and (ck in key or key in ck):
                return pdef
    return None


def _is_non_payable(desc: str, category: str, plan: PlanDefinition) -> bool:
    if category == "non_payable":
        return True
    low = desc.casefold()
    return any(k in low for k in plan.non_payable_keywords)


def adjudicate_plan(facts: ClaimFacts, plan: PlanDefinition) -> Decision:
    steps: list[CalculationStep] = []
    reasons = list(dict.fromkeys(facts.reason_codes + facts.evidence_conflicts))
    ctx = facts.policy_context or {}

    dx_field = facts.fields.get("diagnosis")
    dx_text = str(dx_field.value).casefold() if dx_field and dx_field.value else ""
    proc_text = str(ctx.get("procedure") or "").casefold()
    adm_field = facts.fields.get("admission_date")
    adm_val = adm_field.value if adm_field else None
    start_val = ctx.get("policy_start_date")
    is_accident = bool(ctx.get("accident")) or any(k in str(ctx.get("history") or "").casefold() for k in plan.accident_keywords)

    # 1. Waiting periods
    waiting_reject = False
    waiting_clause = None
    specific_match = next((d for d in plan.specific_waiting_diagnoses if d in dx_text or d in proc_text), None)
    if specific_match:
        if not adm_val or not start_val:
            reasons.append(f"POLICY_CONTEXT_UNAVAILABLE:waiting_period:{specific_match}")
        else:
            try:
                adm_dt = date.fromisoformat(str(adm_val))
                st_dt = date.fromisoformat(str(start_val))
                if adm_dt < _add_months(st_dt, plan.specific_waiting_months):
                    waiting_reject = True
                    waiting_clause = plan.specific_waiting_clause
            except ValueError:
                reasons.append(f"POLICY_CONTEXT_UNAVAILABLE:waiting_period:{specific_match}")
    elif not is_accident and plan.initial_waiting_days > 0:
        if start_val and adm_val:
            try:
                adm_dt = date.fromisoformat(str(adm_val))
                st_dt = date.fromisoformat(str(start_val))
                if adm_dt < st_dt + timedelta(days=plan.initial_waiting_days):
                    waiting_reject = True
                    waiting_clause = plan.initial_waiting_clause
            except ValueError:
                reasons.append("POLICY_CONTEXT_UNAVAILABLE:waiting_period:initial_30_days")
        elif not start_val:
            reasons.append("POLICY_CONTEXT_UNAVAILABLE:waiting_period:initial_30_days")

    # 2. Room limit
    room_type = str(ctx.get("room_type") or "room").casefold()
    is_icu = room_type == "icu"
    si_raw = ctx.get("sum_insured")
    si = Decimal(str(si_raw)) if si_raw is not None else None
    if is_icu:
        room_limit = (
            (si * plan.room_icu_percent_si / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
            if (plan.room_icu_percent_si is not None and si is not None)
            else plan.room_icu_limit_per_day
        )
    else:
        room_limit = (
            (si * plan.room_normal_percent_si / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
            if (plan.room_normal_percent_si is not None and si is not None)
            else plan.room_normal_limit_per_day
        )
    room_rate_raw = ctx.get("room_rate_per_day")
    room_rate = Decimal(str(room_rate_raw)) if room_rate_raw is not None else None
    room_ratio = Decimal("1")
    if room_limit is not None and room_rate is not None and room_rate > room_limit:
        room_ratio = room_limit / room_rate

    # 3. Per-line calculation
    total_billed = sum((l.amount for l in facts.lines), Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)
    line_allowed: list[Decimal] = []
    for line in facts.lines:
        allowed = line.amount
        if _is_non_payable(line.description, line.category, plan):
            steps.append(
                CalculationStep(
                    "exclusion",
                    line.description,
                    {"billed": line.amount, "category": line.category},
                    Decimal("0.00"),
                    plan.non_payable_clause.as_dict() if plan.non_payable_clause else None,
                )
            )
            allowed = Decimal("0.00")
        elif line.category in plan.linked_charge_groups and room_ratio < Decimal("1"):
            adj = (allowed * room_ratio).quantize(CENT, rounding=ROUND_HALF_UP)
            steps.append(
                CalculationStep(
                    "room_rent_proportion",
                    line.description,
                    {"billed": allowed, "room_rate": room_rate, "room_limit": room_limit, "ratio": room_ratio.quantize(Decimal("0.0001"))},
                    adj,
                    plan.proportion_clause.as_dict() if plan.proportion_clause else None,
                )
            )
            allowed = adj
        if waiting_reject and allowed > 0:
            steps.append(
                CalculationStep(
                    "waiting_period",
                    line.description,
                    {"before_waiting": allowed, "diagnosis": dx_text},
                    Decimal("0.00"),
                    waiting_clause.as_dict() if waiting_clause else None,
                )
            )
            allowed = Decimal("0.00")
        line_allowed.append(allowed)

    running_total = sum(line_allowed, Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)

    # 4. Claim sub-limit (cataract)
    if ("cataract" in dx_text or "cataract" in proc_text) and plan.cataract_cap_per_eye is not None and running_total > 0:
        bilateral = any(k in (dx_text + " " + proc_text) for k in ("bilateral", "both eyes"))
        cap = plan.cataract_cap_per_eye * (Decimal("2") if bilateral else Decimal("1"))
        if running_total > cap:
            steps.append(
                CalculationStep(
                    "sub_limit",
                    "Cataract sub-limit",
                    {"before_cap": running_total, "cap": cap, "bilateral": bilateral},
                    cap.quantize(CENT, rounding=ROUND_HALF_UP),
                    plan.cataract_clause.as_dict() if plan.cataract_clause else None,
                )
            )
            scale = cap / running_total
            line_allowed = [(a * scale).quantize(CENT, rounding=ROUND_HALF_UP) for a in line_allowed]
            running_total = cap.quantize(CENT, rounding=ROUND_HALF_UP)

    # 5. Co-pay
    apply_copay = False
    if plan.copay_percent > 0 and running_total > 0:
        if plan.copay_min_age is None:
            apply_copay = True
        else:
            age = ctx.get("member_age")
            if age is not None:
                try:
                    apply_copay = int(age) >= plan.copay_min_age
                except (TypeError, ValueError):
                    reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")
            else:
                reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")
    if apply_copay:
        after_copay = (running_total * (Decimal("100") - plan.copay_percent) / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
        steps.append(
            CalculationStep(
                "copay",
                f"Co-pay ({plan.copay_percent}%)",
                {"allowed": running_total, "percent": plan.copay_percent},
                after_copay,
                plan.copay_clause.as_dict() if plan.copay_clause else None,
            )
        )
        scale = after_copay / running_total if running_total > 0 else Decimal("0")
        line_allowed = [(a * scale).quantize(CENT, rounding=ROUND_HALF_UP) for a in line_allowed]
        running_total = after_copay

    # 6. Reconcile cents & record line_payable steps
    if line_allowed:
        diff = running_total - sum(line_allowed, Decimal("0.00"))
        if diff != Decimal("0.00"):
            line_allowed[-1] = max(Decimal("0.00"), line_allowed[-1] + diff)
    for line, pay_ln in zip(facts.lines, line_allowed):
        steps.append(
            CalculationStep(
                "line_payable",
                line.description,
                {"billed": line.amount, "category": line.category},
                pay_ln.quantize(CENT, rounding=ROUND_HALF_UP),
                plan.coverage_clause.as_dict() if plan.coverage_clause else None,
            )
        )

    payable: Decimal | None = running_total if facts.lines else None
    if payable is None:
        reasons.append("INSUFFICIENT_BILL_EVIDENCE")

    if reasons:
        decision = "query"
    elif payable is None:
        decision = "query"
    elif payable == 0:
        decision = "reject"
    elif payable >= total_billed and total_billed > 0:
        decision = "approve"
    else:
        decision = "partial"

    return Decision(
        decision=decision,
        payable_amount=payable,
        reason_codes=list(dict.fromkeys(reasons)),
        calculation_steps=steps,
        policy_version=f"{plan.plan}/{plan.version}",
        policy_hash=plan.source_sha256,
    )
