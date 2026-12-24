from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from copilot.rules import ClauseRef, PolicyRules, WaitingPeriod


def _clause(raw: object) -> ClauseRef | None:
    if not isinstance(raw, dict):
        return None
    try:
        document = str(raw["document"]).strip()
        page = int(raw["page"])
        section = str(raw["section"]).strip()
        quote = str(raw["quote"]).strip()
    except (KeyError, TypeError, ValueError):
        return None
    if not document or page < 1 or not section or not quote:
        return None
    return ClauseRef(document, page, section, quote)


def _decimal(value: object) -> Decimal:
    if isinstance(value, float):
        raise ValueError("monetary config values must be quoted decimal strings")
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("policy monetary values must be finite")
    return amount


def _index_contains_clause(index: object, reference: ClauseRef) -> bool:
    if isinstance(index, dict):
        if (
            index.get("quote") == reference.quote
            and str(index.get("document", "")) == reference.document
            and str(index.get("section", "")) == reference.section
            and str(index.get("page", "")) == str(reference.page)
        ):
            return True
        return any(_index_contains_clause(value, reference) for value in index.values())
    if isinstance(index, list):
        return any(_index_contains_clause(value, reference) for value in index)
    return False


def policy_for_number(policy_number: str) -> PolicyRules:
    """Load an explicitly mapped policy file; missing or invalid data stays unresolved."""
    root = Path(__file__).resolve().parent.parent / "policies"
    found = None
    for path in root.glob("*/v*/rules.yaml"):
        text = path.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and str(data.get("policy_number", "")) == policy_number:
            found = (path, text, data)
            break
    if found is None:
        return PolicyRules(
            policy_number=policy_number,
            version="unmapped",
            source_sha256="",
            unresolved_rules=("policy_mapping", "coverage_terms"),
        )
    path, text, data = found
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    raw_unresolved = data.get("unresolved_rules", [])
    unresolved: list[str] = (
        list(raw_unresolved)
        if isinstance(raw_unresolved, list)
        else ["POLICY_CONFIG_INVALID"]
    )
    citations: list[ClauseRef] = []
    try:
        supported_top_level = {
            "policy_number",
            "version",
            "effective_from",
            "coverage_clause",
            "room_rent",
            "copay",
            "exclusions",
            "sub_limits",
            "waiting_periods",
            "claim_types",
            "unresolved_rules",
        }
        if set(data) - supported_top_level:
            unresolved.append("unsupported_policy_fields")
        if data.get("claim_types"):
            unresolved.append("claim_type_requirements_not_evaluated")
        coverage = _clause(data.get("coverage_clause"))
        if coverage:
            citations.append(coverage)
        room = data.get("room_rent") or {}
        copay = data.get("copay") or {}
        room_limit = None
        room_clause = None
        linked_groups = frozenset()
        if room:
            if set(room) - {
                "limit_per_day",
                "proportional_deduction",
                "linked_charge_groups",
                "clause_ref",
            }:
                unresolved.append("unsupported_room_rent_rule")
            if room.get("limit_per_day") is not None:
                room_limit = _decimal(room["limit_per_day"])
            room_clause = _clause(room.get("clause_ref"))
            if room_clause:
                citations.append(room_clause)
            linked_groups = frozenset(room.get("linked_charge_groups", []))
            if room_limit is None:
                unresolved.append("room_rent_limit_unresolved")
            if room_clause is None:
                unresolved.append("room_rent_clause_uncited")
            if room.get("proportional_deduction") is not True:
                unresolved.append("room_rent_proportional_rule_unresolved")
            if "room" not in linked_groups:
                unresolved.append("room_rent_category_not_configured")
        copay_percent = None
        copay_clause = None
        copay_min_age = None
        if copay:
            if set(copay) - {"percent", "applies_to", "minimum_age", "clause_ref"}:
                unresolved.append("unsupported_copay_rule")
            applies_to = copay.get("applies_to", ["all"])
            if applies_to != ["all"]:
                unresolved.append("unsupported_copay_scope")
            if copay.get("percent") is not None:
                copay_percent = _decimal(copay["percent"])
            copay_clause = _clause(copay.get("clause_ref"))
            if copay_clause:
                citations.append(copay_clause)
            copay_min_age = int(copay["minimum_age"]) if copay.get("minimum_age") is not None else None
            if copay_percent is None:
                unresolved.append("copay_rule_unresolved")
            if copay_clause is None:
                unresolved.append("copay_clause_uncited")

        exclusions: dict[str, ClauseRef] = {}
        for item in data.get("exclusions", []):
            if set(item) - {"category", "clause_ref"}:
                unresolved.append("unsupported_exclusion_rule")
            ref = _clause(item.get("clause_ref"))
            if ref is None:
                unresolved.append(f"exclusion_clause_uncited:{item.get('category', 'unknown')}")
                continue
            exclusions[str(item["category"]).casefold()] = ref
            citations.append(ref)

        sub_limits: dict[str, tuple[Decimal, ClauseRef]] = {}
        for item in data.get("sub_limits", []):
            if set(item) - {"name", "applies_to_categories", "amount_cap", "clause_ref"}:
                unresolved.append("unsupported_sub_limit_rule")
            ref = _clause(item.get("clause_ref"))
            if ref is None:
                unresolved.append(f"sub_limit_clause_uncited:{item.get('name', 'unknown')}")
                continue
            amount = _decimal(item["amount_cap"])
            citations.append(ref)
            for category in item.get("applies_to_categories", []):
                sub_limits[str(category).casefold()] = (amount, ref)

        waiting_periods: dict[str, WaitingPeriod] = {}
        for item in data.get("waiting_periods", []):
            if set(item) - {
                "name",
                "days",
                "months",
                "applies_to_diagnoses",
                "clause_ref",
            }:
                unresolved.append("unsupported_waiting_period_rule")
            ref = _clause(item.get("clause_ref"))
            if ref is None:
                unresolved.append(f"waiting_period_clause_uncited:{item.get('name', 'unknown')}")
                continue
            for diagnosis in item.get("applies_to_diagnoses", []):
                waiting_periods[str(diagnosis).casefold()] = WaitingPeriod(
                    clause_ref=ref,
                    days=int(item.get("days", 0)),
                    months=int(item.get("months", 0)),
                )
            citations.append(ref)
        clause_index = path.parent / "clauses.json"
        if not clause_index.is_file():
            unresolved.append("CLAUSE_INDEX_MISSING")
        else:
            clause_data = json.loads(clause_index.read_text(encoding="utf-8"))
            for citation in citations:
                if not _index_contains_clause(clause_data, citation):
                    unresolved.append(
                        f"UNCITED_CLAUSE:{citation.section}"
                    )
        return PolicyRules(
            policy_number=policy_number,
            version=str(data.get("version") or path.parent.name),
            source_sha256=digest,
            coverage_clause=coverage,
            room_rent_limit_per_day=room_limit,
            room_rent_clause=room_clause,
            linked_charge_groups=linked_groups,
            copay_percent=copay_percent,
            copay_clause=copay_clause,
            exclusions=exclusions,
            sub_limits=sub_limits,
            waiting_periods=waiting_periods,
            copay_min_age=copay_min_age,
            unresolved_rules=tuple(dict.fromkeys(unresolved)),
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return PolicyRules(
            policy_number=policy_number,
            version=str(data.get("version") or path.parent.name),
            source_sha256=digest,
            unresolved_rules=("POLICY_CONFIG_INVALID",),
        )
