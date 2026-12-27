from __future__ import annotations

from dataclasses import dataclass, field
from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from copilot.models import CalculationStep, ClaimFacts, Decision

CENT = Decimal("0.01")


@dataclass(frozen=True)
class ClauseRef:
    document: str
    page: int
    section: str
    quote: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "document": self.document,
            "page": self.page,
            "section": self.section,
            "quote": self.quote,
        }


@dataclass(frozen=True)
class WaitingPeriod:
    clause_ref: ClauseRef
    days: int = 0
    months: int = 0


@dataclass(frozen=True)
class PolicyRules:
    policy_number: str
    version: str
    source_sha256: str
    coverage_clause: ClauseRef | None = None
    room_rent_limit_per_day: Decimal | None = None
    room_rent_clause: ClauseRef | None = None
    linked_charge_groups: frozenset[str] = frozenset()
    copay_percent: Decimal | None = None
    copay_clause: ClauseRef | None = None
    exclusions: dict[str, ClauseRef] = field(default_factory=dict)
    sub_limits: dict[str, tuple[Decimal, ClauseRef]] = field(default_factory=dict)
    waiting_periods: dict[str, WaitingPeriod] = field(default_factory=dict)
    copay_min_age: int | None = None
    unresolved_rules: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        monetary_values = [
            self.room_rent_limit_per_day,
            self.copay_percent,
            *(cap for cap, _ref in self.sub_limits.values()),
        ]
        if any(value is not None and not isinstance(value, Decimal) for value in monetary_values):
            raise TypeError("policy monetary values must be Decimal")
        if any(value is not None and not value.is_finite() for value in monetary_values):
            raise ValueError("policy monetary values must be finite")
        if self.room_rent_limit_per_day is not None and self.room_rent_limit_per_day < 0:
            raise ValueError("room rent limit cannot be negative")
        if self.copay_percent is not None and not Decimal("0") <= self.copay_percent <= Decimal("100"):
            raise ValueError("co-pay percent must be between zero and one hundred")
        if any(cap < 0 for cap, _ref in self.sub_limits.values()):
            raise ValueError("sub-limit caps cannot be negative")
        if self.coverage_clause is None and not self.unresolved_rules:
            raise ValueError("configured policy requires a cited coverage clause")
        if self.room_rent_limit_per_day is not None and self.room_rent_clause is None:
            raise ValueError("room rent rule requires a clause citation")
        if self.copay_percent is not None and self.copay_clause is None:
            raise ValueError("co-pay rule requires a clause citation")
        if any(ref is None for ref in self.exclusions.values()):
            raise ValueError("exclusions require clause citations")
        if any(ref is None for _cap, ref in self.sub_limits.values()):
            raise ValueError("sub-limits require clause citations")
        if any(not isinstance(rule, WaitingPeriod) for rule in self.waiting_periods.values()):
            raise TypeError("waiting periods must include a cited WaitingPeriod")

    @property
    def citations(self) -> tuple[ClauseRef, ...]:
        refs = [
            self.coverage_clause,
            self.room_rent_clause,
            self.copay_clause,
            *self.exclusions.values(),
            *(ref for _cap, ref in self.sub_limits.values()),
            *(rule.clause_ref for rule in self.waiting_periods.values()),
        ]
        return tuple(dict.fromkeys(ref for ref in refs if ref is not None))


def adjudicate(facts: ClaimFacts, policy: PolicyRules) -> Decision:
    """Apply configured terms only; all monetary arithmetic is Decimal-only."""
    steps: list[CalculationStep] = []
    reasons = list(dict.fromkeys(facts.reason_codes + facts.evidence_conflicts))
    diagnosis_field = facts.fields.get("diagnosis")
    if diagnosis_field is None or not diagnosis_field.value:
        reasons.append("DIAGNOSIS_MISSING")
    if policy.unresolved_rules:
        reasons.extend(f"POLICY_RULE_UNRESOLVED:{r}" for r in policy.unresolved_rules)
    if policy.coverage_clause is None:
        reasons.append("UNCITED_CLAUSE:coverage")

    waiting_applies = False
    waiting_context_unresolved = False
    diagnosis = facts.fields.get("diagnosis")
    diagnosis_text = str(diagnosis.value).casefold() if diagnosis and diagnosis.value else ""
    admission_field = facts.fields.get("admission_date")
    admission_value = admission_field.value if admission_field else None
    for condition, rule in policy.waiting_periods.items():
        if condition.casefold() not in diagnosis_text:
            continue
        start_value = facts.policy_context.get("policy_start_date")
        if not admission_value or not start_value:
            reasons.append(f"POLICY_CONTEXT_UNAVAILABLE:waiting_period:{condition}")
            waiting_context_unresolved = True
            continue
        try:
            admission = date.fromisoformat(str(admission_value))
            policy_start = date.fromisoformat(str(start_value))
        except ValueError:
            reasons.append(f"POLICY_CONTEXT_UNAVAILABLE:waiting_period:{condition}")
            waiting_context_unresolved = True
            continue
        threshold = _add_months(policy_start, rule.months)
        if rule.days:
            from datetime import timedelta

            threshold += timedelta(days=rule.days)
        waiting_applies = waiting_applies or admission < threshold

    billed_room_daily: Decimal | None = None
    for line in facts.lines:
        if line.category == "room":
            billed_room_daily = line.amount
            break
    room_ratio = Decimal("1")
    if policy.room_rent_limit_per_day is not None:
        if policy.room_rent_clause is None:
            reasons.append("UNCITED_POLICY_RULE:room_rent")
        elif billed_room_daily is not None and billed_room_daily > policy.room_rent_limit_per_day:
            room_ratio = policy.room_rent_limit_per_day / billed_room_daily

    running_sub_limits: dict[str, Decimal] = {}
    total = Decimal("0.00")
    for line in facts.lines:
        original = line.amount
        allowed = original
        if line.category in policy.exclusions:
            ref = policy.exclusions[line.category]
            allowed = Decimal("0")
            steps.append(CalculationStep(
                "exclusion", line.description,
                {"billed": original, "category": line.category},
                allowed, ref.as_dict(),
            ))
        else:
            if (
                line.category in policy.linked_charge_groups
                and room_ratio < Decimal("1")
            ):
                if policy.room_rent_clause is None:
                    reasons.append("UNCITED_POLICY_RULE:room_rent")
                else:
                    adjusted = allowed * room_ratio
                    steps.append(CalculationStep(
                        "room_rent_proportion", line.description,
                        {"billed": allowed, "ratio": room_ratio},
                        adjusted.quantize(CENT, rounding=ROUND_HALF_UP),
                        policy.room_rent_clause.as_dict(),
                    ))
                    allowed = adjusted
            if line.category in policy.sub_limits:
                cap, ref = policy.sub_limits[line.category]
                prior = running_sub_limits.get(line.category, Decimal("0"))
                remaining = max(Decimal("0"), cap - prior)
                adjusted = min(allowed, remaining)
                running_sub_limits[line.category] = prior + adjusted
                steps.append(CalculationStep(
                    "sub_limit", line.description,
                    {"before_cap": allowed, "prior_category_total": prior, "cap": cap},
                    adjusted.quantize(CENT, rounding=ROUND_HALF_UP),
                    ref.as_dict(),
                ))
                allowed = adjusted
        if waiting_applies:
            assert policy.waiting_periods
            applicable = next(
                item for key, item in policy.waiting_periods.items()
                if key.casefold() in diagnosis_text
            )
            before_waiting = allowed
            allowed = Decimal("0")
            steps.append(CalculationStep(
                "waiting_period",
                line.description,
                {
                    "diagnosis": diagnosis_text,
                    "admission_date": admission_value,
                    "before_waiting": before_waiting,
                },
                allowed,
                applicable.clause_ref.as_dict(),
            ))
        if policy.copay_percent is not None:
            should_apply_copay = True
            if policy.copay_min_age is not None:
                age = facts.policy_context.get("member_age")
                if age is None:
                    reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")
                    waiting_context_unresolved = True
                    should_apply_copay = False
                else:
                    try:
                        should_apply_copay = int(age) >= policy.copay_min_age
                    except (TypeError, ValueError):
                        reasons.append("POLICY_CONTEXT_UNAVAILABLE:copay_age")
                        waiting_context_unresolved = True
                        should_apply_copay = False
            if should_apply_copay:
                if policy.copay_clause is None:
                    reasons.append("UNCITED_POLICY_RULE:copay")
                else:
                    after_copay = allowed * (Decimal("100") - policy.copay_percent) / Decimal("100")
                    steps.append(CalculationStep(
                        "copay", line.description,
                        {"allowed": allowed, "percent": policy.copay_percent},
                        after_copay.quantize(CENT, rounding=ROUND_HALF_UP),
                        policy.copay_clause.as_dict(),
                    ))
                    allowed = after_copay
        payable_line = allowed.quantize(CENT, rounding=ROUND_HALF_UP)
        total += payable_line
        steps.append(CalculationStep(
            "line_payable", line.description,
            {"billed": original, "category": line.category},
            payable_line,
            policy.coverage_clause.as_dict() if policy.coverage_clause else None,
        ))

    has_total = facts.fields.get("total_billed") is not None and (
        facts.fields["total_billed"].value is not None
    )
    if (
        not facts.lines
        or not has_total
        or policy.unresolved_rules
        or waiting_context_unresolved
        or policy.coverage_clause is None
    ):
        if not facts.lines or not has_total:
            reasons.append("INSUFFICIENT_BILL_EVIDENCE")
        payable: Decimal | None = None
    else:
        payable = total.quantize(CENT, rounding=ROUND_HALF_UP)

    blocking_reasons = [
        reason for reason in reasons
        if not reason.startswith("MISSING_DOCUMENT:") and reason != "DUPLICATE_BILL"
    ]
    if blocking_reasons:
        decision = "query"
    elif payable is None:
        decision = "query"
    elif payable == 0:
        decision = "reject"
    elif payable == sum((line.amount for line in facts.lines), Decimal("0")):
        decision = "approve"
    else:
        decision = "partial"
    return Decision(
        decision=decision,
        payable_amount=payable,
        reason_codes=list(dict.fromkeys(reasons)),
        calculation_steps=steps,
        policy_version=policy.version,
        policy_hash=policy.source_sha256,
    )


def _add_months(value: date, months: int) -> date:
    if not months:
        return value
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(value.day, monthrange(year, month)[1]))
