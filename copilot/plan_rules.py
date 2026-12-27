from __future__ import annotations

import hashlib
import json
import re
import difflib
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
    day_care_procedures: tuple[str, ...] = ()
    effective_from: str | None = None
    effective_to: str | None = None
    day_care_enabled: bool = False
    day_care_clause: ClauseRef | None = None
    non_network_copay_percent: Decimal = Decimal("0")
    network_copay_clause: ClauseRef | None = None
    copay_total_cap_percent: Decimal = Decimal("100")
    sum_insured_clause: ClauseRef | None = None
    wording_pdf: str | None = None
    unresolved_rules: tuple[str, ...] = ()
    citations: tuple[ClauseRef, ...] = field(default_factory=tuple)


def _resolve_clause(clauses: list[dict[str, Any]], section: str | None, fallback_doc: str) -> ClauseRef | None:
    if not section:
        return None
    for item in clauses:
        if str(item.get("section", "")) == str(section):
            quote = str(item.get("quote") or "").strip()
            if not quote:
                return None
            return ClauseRef(
                document=str(item.get("document") or fallback_doc),
                page=int(item.get("page") or 1),
                section=str(section),
                quote=quote,
            )
    return None


def load_plan(
    plan: str,
    root: Path | None = None,
    version: str = "v1",
) -> PlanDefinition | None:
    plan_root = (root or POLICIES_ROOT) / plan
    base = plan_root / version
    rules_path = base / "rules.yaml"
    if not rules_path.is_file():
        return None
    raw_text = rules_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text) or {}
    sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    clauses_path = base / "clauses.json"
    if not clauses_path.is_file():
        clauses_path = plan_root / "clauses.json"
    clauses: list[dict[str, Any]] = []
    c_data: dict[str, Any] = {}
    doc_name = f"{plan}_policy_wording.pdf"
    if clauses_path.is_file():
        c_data = json.loads(clauses_path.read_text(encoding="utf-8"))
        clauses = list(c_data.get("clauses") or [])
        doc_name = str(c_data.get("document") or doc_name)
    unresolved: list[str] = []
    unsupported = _unsupported_policy_fields(data)
    unresolved.extend(f"UNSUPPORTED_RULE_FIELD:{path}" for path in unsupported)
    wording_name = data.get("wording_pdf")
    source_pdf = base / str(wording_name) if wording_name else (root or POLICIES_ROOT) / f"{plan}_policy_wording.pdf"
    if wording_name and not source_pdf.is_file():
        unresolved.append("POLICY_WORDING_PDF_MISSING")
    indexed_hash = c_data.get("source_sha256") if clauses_path.is_file() else None
    if indexed_hash and source_pdf.is_file() and indexed_hash != hashlib.sha256(source_pdf.read_bytes()).hexdigest():
        unresolved.append("CLAUSE_INDEX_STALE")

    rr = data.get("room_rent") or {}
    sl = (data.get("claim_sub_limits") or {}).get("cataract") or {}
    cp = data.get("copay") or {}
    network_cp = data.get("non_network_copay") or {}
    day_care = data.get("day_care") or {}
    wp = data.get("waiting_periods") or {}
    wp_init = wp.get("initial_30_days") or {}
    wp_spec = wp.get("specific_24_months") or {}
    np_cfg = data.get("non_payable_items") or {}

    def resolve(rule: str, section: Any, configured: bool = True) -> ClauseRef | None:
        if section is None:
            if configured: unresolved.append(f"UNCITED_CLAUSE:{rule}:missing")
            return None
        ref = _resolve_clause(clauses, str(section), doc_name)
        if ref is None: unresolved.append(f"UNCITED_CLAUSE:{rule}:{section}")
        return ref

    cov_ref = resolve("coverage", data.get("coverage_clause"))
    room_ref = resolve("room_rent", rr.get("room_clause"), bool(rr))
    prop_ref = resolve("room_proportion", rr.get("proportion_clause"), bool(rr.get("linked_charge_groups")))
    cat_ref = resolve("cataract", sl.get("clause"), sl.get("amount_per_eye") is not None)
    copay_ref = resolve("copay", cp.get("clause"), cp.get("percent") is not None)
    wp_init_ref = resolve("waiting_initial", wp_init.get("clause"), int(wp_init.get("days", 0)) > 0)
    wp_spec_ref = resolve("waiting_specific", wp_spec.get("clause"), bool(wp_spec.get("diagnoses")))
    np_ref = resolve("non_payable", np_cfg.get("clause"), bool(np_cfg.get("keywords")))
    day_care_ref = resolve("day_care", day_care.get("clause"), bool(day_care.get("enabled")))
    network_cp_ref = resolve("non_network_copay", network_cp.get("clause"), network_cp.get("percent") is not None)
    si_ref = resolve("sum_insured", data.get("sum_insured_clause"), data.get("sum_insured_clause") is not None)

    all_refs = tuple(
        dict.fromkeys(
            r for r in (cov_ref, room_ref, prop_ref, cat_ref, copay_ref, wp_init_ref, wp_spec_ref, np_ref, day_care_ref, network_cp_ref, si_ref) if r is not None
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
        day_care_procedures=tuple(str(k).casefold() for k in (data.get("day_care_procedures") or [])),
        effective_from=str(data.get("effective_from")) if data.get("effective_from") else None,
        effective_to=str(data.get("effective_to")) if data.get("effective_to") else None,
        day_care_enabled=bool(day_care.get("enabled")),
        day_care_clause=day_care_ref,
        non_network_copay_percent=Decimal(str(network_cp.get("percent", "0"))),
        network_copay_clause=network_cp_ref,
        copay_total_cap_percent=Decimal(str(data.get("copay_total_cap_percent", "100"))),
        sum_insured_clause=si_ref,
        wording_pdf=source_pdf.name if source_pdf.is_file() else None,
        unresolved_rules=tuple(dict.fromkeys(unresolved)),
        citations=all_refs,
    )


_SUPPORTED_POLICY_FIELDS: dict[str, Any] = {
    "schema_version": None,
    "plan": None,
    "version": None,
    "plan_names": None,
    "coverage_clause": None,
    "sum_insured_clause": None,
    "accident_keywords": None,
    "effective_from": None,
    "effective_to": None,
    "wording_pdf": None,
    "copay_total_cap_percent": None,
    "day_care_procedures": None,
    "room_rent": {"normal_limit_per_day": None, "icu_limit_per_day": None, "normal_limit_percent_si": None, "icu_limit_percent_si": None, "linked_charge_groups": None, "room_clause": None, "proportion_clause": None},
    "claim_sub_limits": {"cataract": {"amount_per_eye": None, "double_for_bilateral": None, "clause": None}},
    "copay": {"percent": None, "min_age": None, "clause": None},
    "waiting_periods": {"initial_30_days": {"days": None, "applies_to_all_illness": None, "excludes_accidents": None, "clause": None}, "specific_24_months": {"months": None, "diagnoses": None, "clause": None}},
    "non_payable_items": {"keywords": None, "clause": None},
    "day_care": {"enabled": None, "clause": None},
    "non_network_copay": {"percent": None, "clause": None},
}


def _unsupported_policy_fields(data: Any, schema: dict[str, Any] | None = None, prefix: str = "") -> list[str]:
    if not isinstance(data, dict):
        return [prefix or "<root>"]
    allowed = schema if schema is not None else _SUPPORTED_POLICY_FIELDS
    unsupported: list[str] = []
    for key, value in data.items():
        name = str(key)
        path = f"{prefix}.{name}" if prefix else name
        if name not in allowed:
            unsupported.append(path)
        elif isinstance(allowed[name], dict):
            if isinstance(value, dict):
                unsupported.extend(_unsupported_policy_fields(value, allowed[name], path))
            elif value is not None:
                unsupported.append(path)
    return unsupported


def _registry_entries(root: Path | None = None) -> list[dict[str, Any]]:
    registry_path = (root or POLICIES_ROOT) / "registry.yaml"
    if not registry_path.is_file():
        return []
    raw = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    entries = raw.get("versions") if isinstance(raw, dict) else None
    return [entry for entry in entries or [] if isinstance(entry, dict)]


def _registry_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def load_plan_for_date(
    plan: str,
    admission_date: date | str,
    root: Path | None = None,
) -> PlanDefinition | None:
    try:
        admitted = admission_date if isinstance(admission_date, date) else date.fromisoformat(str(admission_date))
    except (TypeError, ValueError):
        return None
    entries = [entry for entry in _registry_entries(root) if entry.get("plan") == plan]
    if not entries:
        return load_plan(plan, root=root)
    selected: list[dict[str, Any]] = []
    for entry in entries:
        start = _registry_date(entry.get("effective_from"))
        end = _registry_date(entry.get("effective_to"))
        if (start is None or admitted >= start) and (end is None or admitted <= end):
            selected.append(entry)
    if len(selected) != 1:
        return None
    entry = selected[0]
    definition = load_plan(plan, root=root, version=str(entry.get("version") or ""))
    if definition is None:
        return None
    from dataclasses import replace
    return replace(
        definition,
        effective_from=str(entry["effective_from"]) if entry.get("effective_from") else None,
        effective_to=str(entry["effective_to"]) if entry.get("effective_to") else None,
    )


def _latest_plan(plan: str, root: Path | None = None) -> PlanDefinition | None:
    entries = [entry for entry in _registry_entries(root) if entry.get("plan") == plan]
    if not entries:
        return load_plan(plan, root=root)
    entry = max(entries, key=lambda item: _registry_date(item.get("effective_from")) or date.min)
    definition = load_plan(plan, root=root, version=str(entry.get("version") or ""))
    if definition is None:
        return None
    from dataclasses import replace
    return replace(
        definition,
        effective_from=str(entry["effective_from"]) if entry.get("effective_from") else None,
        effective_to=str(entry["effective_to"]) if entry.get("effective_to") else None,
    )


def plan_for_name(
    plan_name: str | None,
    root: Path | None = None,
    admission_date: date | str | None = None,
) -> PlanDefinition | None:
    key = _letters_only(plan_name)
    if not key:
        return None
    matches: list[tuple[float, str]] = []
    for plan_id in ("smart", "family", "senior"):
        pdef = _latest_plan(plan_id, root=root)
        if pdef is None:
            continue
        for candidate in pdef.plan_names:
            ck = _letters_only(candidate)
            if ck and ck in key:
                return load_plan_for_date(plan_id, admission_date, root) if admission_date is not None else pdef
            if ck:
                matches.append((difflib.SequenceMatcher(None, key, ck).ratio(), plan_id))
    matches.sort(key=lambda item: item[0], reverse=True)
    if matches and matches[0][0] >= 0.85 and (len(matches) == 1 or matches[0][0] - matches[1][0] >= 0.1):
        return load_plan_for_date(matches[0][1], admission_date, root) if admission_date is not None else _latest_plan(matches[0][1], root)
    return None


def _is_non_payable(desc: str, category: str, plan: PlanDefinition) -> bool:
    if category == "non_payable":
        return True
    low = desc.casefold()
    return any(k in low for k in plan.non_payable_keywords)


def _contains_phrase(text: str, phrase: str) -> bool:
    words = re.escape(phrase).split(r"\ ")
    if not words:
        return False
    words[-1] += r"(?:es|s)?" if phrase.casefold().endswith(("s", "x", "z", "ch", "sh")) else r"s?"
    return bool(re.search(r"\b" + r"\s+".join(words) + r"\b", text, re.I))


def adjudicate_plan(facts: ClaimFacts, plan: PlanDefinition) -> Decision:
    steps: list[CalculationStep] = []
    reasons = list(dict.fromkeys(facts.reason_codes + facts.evidence_conflicts))
    ctx = facts.policy_context or {}

    dx_field = facts.fields.get("diagnosis")
    dx_text = str(dx_field.value).casefold() if dx_field and dx_field.value else ""
    if not dx_text:
        reasons.append("DIAGNOSIS_MISSING")
    proc_text = str(ctx.get("procedure") or "").casefold()
    adm_field = facts.fields.get("admission_date")
    adm_val = adm_field.value if adm_field else None
    start_val = ctx.get("policy_start_date")
    accident_text = " ".join(str(ctx.get(k) or "") for k in ("history", "procedure")) + " " + dx_text
    is_accident = bool(ctx.get("accident")) or any(_contains_phrase(accident_text.casefold(), k) for k in plan.accident_keywords)
    claim_type = str(ctx.get("claim_type") or "inpatient").casefold()
    if claim_type not in {"inpatient", "daycare"}:
        claim_type = "inpatient"
    reasons.append("CLAIM_TYPE_DAYCARE" if claim_type == "daycare" else "CLAIM_TYPE_INPATIENT")
    day_care_active = plan.day_care_enabled and claim_type == "daycare"

    # 1. Waiting periods
    waiting_reject = False
    waiting_clause = None
    specific_text = dx_text + " " + proc_text
    specific_match = next((d for d in plan.specific_waiting_diagnoses if _contains_phrase(specific_text, d)), None)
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

    dis_field = facts.fields.get("discharge_date")
    if adm_val and dis_field and dis_field.value:
        try:
            if (
                date.fromisoformat(str(adm_val)) == date.fromisoformat(str(dis_field.value))
                and not day_care_active
                and not any(_contains_phrase(dx_text + " " + proc_text, item) for item in plan.day_care_procedures)
            ):
                reasons.append("HOSPITALISATION_UNDER_24H_REVIEW")
        except ValueError:
            pass
    created = ctx.get("claim_created_at")
    if created and dis_field and dis_field.value:
        try:
            submitted = date.fromisoformat(str(created)[:10])
            discharged = date.fromisoformat(str(dis_field.value))
            if (submitted - discharged).days > 30: reasons.append("LATE_SUBMISSION_REVIEW")
        except ValueError:
            pass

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
    room_lines = [line for line in facts.lines if line.category in {"room", "icu"}]
    if room_lines and room_rate is None and not day_care_active:
        reasons.append("POLICY_CONTEXT_UNAVAILABLE:room_rate")
    if ctx.get("room_rate_conflicts"):
        reasons.append("EXTRACTION_UNCERTAIN:room_rate")

    # 3. Per-line calculation
    total_billed = sum((l.amount for l in facts.lines if l.amount is not None), Decimal("0.00")).quantize(CENT, rounding=ROUND_HALF_UP)
    line_allowed: list[Decimal] = []
    priced_lines = []
    for line in facts.lines:
        if line.amount is None:
            continue
        priced_lines.append(line)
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
        elif line.category in plan.linked_charge_groups and not day_care_active:
            line_ratio = room_ratio
            line_limit = room_limit
            line_rate_raw = (ctx.get("room_rates_by_line") or {}).get(line.description) if line.category in {"room", "icu"} else None
            line_rate = Decimal(str(line_rate_raw)) if line_rate_raw is not None else room_rate
            if line.category == "icu":
                line_limit = ((si * plan.room_icu_percent_si / Decimal("100")) if si is not None and plan.room_icu_percent_si is not None else plan.room_icu_limit_per_day)
                if line_limit is not None and line_rate is not None and line_rate > line_limit:
                    line_ratio = line_limit / line_rate
            elif line.category == "room" and line_limit is not None and line_rate is not None and line_rate > line_limit:
                line_ratio = line_limit / line_rate
            if ctx.get("room_rate_conflicts"):
                line_ratio = Decimal("1")
            adj = (allowed * line_ratio).quantize(CENT, rounding=ROUND_HALF_UP) if line_ratio < Decimal("1") else allowed
            if line_ratio < Decimal("1"):
                steps.append(
                    CalculationStep(
                        "room_rent_proportion",
                        line.description,
                        {"billed": allowed, "room_rate": line_rate, "room_limit": line_limit, "ratio": line_ratio.quantize(Decimal("0.0001")), "normal_room_ratio": room_ratio.quantize(Decimal("0.0001")), "icu_ratio": line_ratio if line.category == "icu" else Decimal("1"), "room_rate_source": ctx.get("room_rate_source")},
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

    # 5. Co-pay. M7 network co-pay stacks with age co-pay, subject to the ruleset cap.
    age_percent = Decimal("0")
    if plan.copay_percent > 0 and running_total > 0:
        if plan.copay_min_age is None:
            age_percent = plan.copay_percent
        else:
            age = ctx.get("member_age")
            if age is not None:
                try:
                    if int(age) >= plan.copay_min_age:
                        age_percent = plan.copay_percent
                except (TypeError, ValueError):
                    reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")
            else:
                reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")

    network_percent = Decimal("0")
    network_known = ctx.get("network_status")
    if plan.non_network_copay_percent > 0 and running_total > 0:
        if network_known is False:
            network_percent = plan.non_network_copay_percent
        elif network_known is not True:
            reasons.append("POLICY_CONTEXT_UNAVAILABLE:network_status")

    copay_base = running_total
    copay_cap = plan.copay_total_cap_percent
    applied_network_percent = min(
        network_percent,
        max(Decimal("0"), copay_cap - age_percent),
    )
    total_copay_percent = min(copay_cap, age_percent + applied_network_percent)

    if age_percent > 0:
        after_age_copay = (copay_base * (Decimal("100") - age_percent) / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
        steps.append(CalculationStep(
            "copay",
            f"Age co-pay ({age_percent}%)",
            {"allowed": copay_base, "percent": age_percent, "age_percent": age_percent},
            after_age_copay,
            plan.copay_clause.as_dict() if plan.copay_clause else None,
        ))
        scale = after_age_copay / running_total if running_total > 0 else Decimal("0")
        line_allowed = [(a * scale).quantize(CENT, rounding=ROUND_HALF_UP) for a in line_allowed]
        running_total = after_age_copay

    if applied_network_percent > 0:
        after_all_copays = (copay_base * (Decimal("100") - total_copay_percent) / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
        effective_network_percent = (
            (applied_network_percent * Decimal("100") / (Decimal("100") - age_percent)).quantize(Decimal("0.0001"))
            if age_percent < Decimal("100") else Decimal("0")
        )
        steps.append(CalculationStep(
            "network_copay",
            f"Non-network co-pay ({applied_network_percent}% added; total {total_copay_percent}% of {copay_cap}% cap)",
            {
                "allowed": running_total,
                "requested_percent": network_percent,
                "applied_percent_points": applied_network_percent,
                "effective_percent": effective_network_percent,
                "age_percent": age_percent,
                "total_copay_percent": total_copay_percent,
                "total_cap_percent": copay_cap,
                "network_status": False,
            },
            after_all_copays,
            plan.network_copay_clause.as_dict() if plan.network_copay_clause else None,
        ))
        scale = after_all_copays / running_total if running_total > 0 else Decimal("0")
        line_allowed = [(a * scale).quantize(CENT, rounding=ROUND_HALF_UP) for a in line_allowed]
        running_total = after_all_copays
        if network_percent > applied_network_percent:
            reasons.append("NETWORK_COPAY_TOTAL_CAP_APPLIED")

    available_raw = ctx.get("available_sum_insured", si_raw)
    available_si = Decimal(str(available_raw)) if available_raw is not None else None
    if available_si is not None and running_total > available_si:
        before_cap = running_total
        running_total = max(Decimal("0.00"), available_si)
        scale = running_total / before_cap if before_cap > 0 else Decimal("0")
        line_allowed = [(a * scale).quantize(CENT, rounding=ROUND_HALF_UP) for a in line_allowed]
        cap_clause = plan.sum_insured_clause
        steps.append(CalculationStep("sum_insured_cap", "Sum insured cap", {"before_cap": before_cap, "sum_insured": si, "available_sum_insured": available_si}, running_total, cap_clause.as_dict() if cap_clause else None))
    if available_si is not None and not ctx.get("policy_start_date"):
        reasons.append("SUM_INSURED_BALANCE_UNVERIFIED")

    # 6. Reconcile cents & record line_payable steps
    if line_allowed:
        diff = running_total - sum(line_allowed, Decimal("0.00"))
        if diff != Decimal("0.00"):
            line_allowed[-1] = max(Decimal("0.00"), line_allowed[-1] + diff)
    for line, pay_ln in zip(priced_lines, line_allowed):
        steps.append(
            CalculationStep(
                "line_payable",
                line.description,
                {"billed": line.amount, "category": line.category},
                pay_ln.quantize(CENT, rounding=ROUND_HALF_UP),
                plan.coverage_clause.as_dict() if plan.coverage_clause else None,
            )
        )

    payable: Decimal | None = running_total if priced_lines else None
    if plan.unresolved_rules:
        payable = None
    if payable is None:
        reasons.append("INSUFFICIENT_BILL_EVIDENCE")

    blocking_reasons = [r for r in reasons if r not in {
        "LATE_SUBMISSION_REVIEW",
        "CLAIM_TYPE_INPATIENT",
        "CLAIM_TYPE_DAYCARE",
        "NETWORK_COPAY_TOTAL_CAP_APPLIED",
    } and not r.startswith("MISSING_DOCUMENT:") and r != "DUPLICATE_BILL"]
    if blocking_reasons:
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
