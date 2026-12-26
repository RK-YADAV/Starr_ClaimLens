from __future__ import annotations

from dataclasses import replace

from copilot.agents.context import ClaimContext, Fact
from copilot.agents.chatbot import ClaimChatbotAgent, detect_intents
from copilot.agents.sources import narrative_view


def _context() -> ClaimContext:
    return ClaimContext(
        claim_id="CLM004",
        audience="officer",
        language="en",
        summary={"policy_number": "POL-1"},
        decision={
            "decision": "partial",
            "billed": "5000.00",
            "payable": "4500.00",
            "open_items": 1,
            "reason_labels": ["Room rent limit"],
        },
        waterfall=[
            {
                "label": "Co-pay",
                "amount": "500.00",
                "section": "§4.4",
                "quote": "A 10% co-pay applies.",
                "plain_reason": "Member co-pay",
                "fact_id": "F4",
            }
        ],
        lines=[
            {
                "description": "Room rent",
                "billed": "5000.00",
                "payable": "4500.00",
                "reasons": [{"label": "Co-pay"}],
                "ref": "bill.pdf p.1 L.4",
                "fact_id": "F3",
            }
        ],
        rules=[
            {
                "kind": "copay",
                "label": "Co-pay",
                "detail": "10% of allowed charges",
                "section": "4.4",
                "quote": "A 10% co-pay applies.",
                "ref": "policy.pdf p.1",
                "fact_id": "F4",
            }
        ],
        flags=[],
        documents=[
            {
                "filename": "bill.pdf",
                "classification": "bill",
                "page_count": 1,
                "ref": "bill.pdf p.1",
                "fact_id": "F5",
            }
        ],
        core={"status": "not_synced"},
        next_steps=["Verify the billed and allowed amounts."],
        facts=[
            Fact("F1", "claim", "Claim ID CLM004.", "CLM004"),
            Fact("F2", "decision", "Decision partial; billed INR 5000.00; payable INR 4500.00.", "4500.00"),
            Fact("F3", "line", "Room rent billed INR 5000.00 and payable INR 4500.00.", "4500.00", "bill.pdf p.1 L.4"),
            Fact("F4", "rule", "Co-pay 10% of allowed charges.", "10%", "policy.pdf p.1 §4.4"),
            Fact("F5", "document", "bill.pdf, bill, 1 page.", "1", "bill.pdf p.1"),
        ],
    )


def test_bill_intent_and_question_cues():
    assert "lines" in detect_intents("List the bill lines")
    response = ClaimChatbotAgent().answer(_context(), "List the bill lines")
    rendered = " ".join(response["sections"]["breakdown"])
    assert "Room rent" in rendered
    assert "₹5,000" in rendered
    assert "₹4,500" in rendered
    assert response["claim_id"] == "CLM004"
    assert "F3" in response["fact_ids"]


def test_policy_intent_includes_rate_or_copay_rules_and_citations():
    response = ClaimChatbotAgent().answer(_context(), "How much did co-pay take?")
    assert response["sections"]["policy"]
    assert "10%" in response["sections"]["policy"][0]["detail"]
    assert response["sections"]["policy"][0]["fact_id"] == "F4"
    assert response["citations"][0]["ref"] == "policy.pdf p.1 §4.4"


def test_grounding_rejects_invented_bare_amount_and_allows_claim_id():
    agent = ClaimChatbotAgent()
    assert agent.validate_text("Claim CLM004 is partial.", _context()) == []
    assert agent.validate_text("The bill includes 9999 extra.", _context()) == ["9999"]


def test_context_pack_selects_intent_sections_and_trims_items():
    ctx = _context()
    packed = ctx.pack({"lines"})
    assert packed["lines"][0]["fact_id"] == "F3"
    assert "rules" not in packed
    assert any(fact["id"] == "F3" for fact in packed["facts"])

    trimmed = ctx.pack({"lines"}, budget_chars=250)
    assert trimmed["omitted"]["lines"] == 1


def test_grounding_accepts_date_without_year_only_when_day_and_month_match():
    ctx = replace(
        _context(),
        facts=[
            *_context().facts,
            Fact("F6", "dates", "Admission date was 2024-02-04.", "2024-02-04"),
        ],
    )
    agent = ClaimChatbotAgent()
    assert agent.validate_text("Admission was 4 February.", ctx) == []
    assert agent.validate_text("Admission was 5 February.", ctx) == ["--02-05"]


def test_configured_chat_client_returns_only_grounded_llm_answers():
    class GroundedClient:
        def complete(self, messages):
            return {
                "status": "ok",
                "model": "gpt-4.1-mini",
                "response": {
                    "answer": "Claim CLM004 is PARTIAL with payable INR 4500.00.",
                    "fact_ids": ["F1", "F2"],
                },
            }

    response = ClaimChatbotAgent(client=GroundedClient()).answer(
        _context(), "Why is this claim partial?"
    )
    assert response["mode"] == "llm"
    assert response["model"] == "gpt-4.1-mini"
    assert response["fact_ids"] == ["F1", "F2"]


def test_configured_chat_client_falls_back_on_invented_bare_amount():
    class HallucinatingClient:
        def complete(self, messages):
            return {
                "status": "ok",
                "response": {
                    "answer": "Claim CLM004 is PARTIAL and pays 9999.",
                    "fact_ids": ["F1", "F2"],
                },
            }

    response = ClaimChatbotAgent(client=HallucinatingClient()).answer(
        _context(), "Why is this claim partial?"
    )
    assert response["mode"] == "deterministic"
    assert response["fallback_reason"] == "llm_validation_failed"


def test_version_a_rows_include_applied_policy_rules_and_waiting_statuses():
    citation = lambda section: {
        "document": "smart_policy_wording.pdf",
        "page": 3,
        "section": section,
        "quote": f"Clause {section} applies.",
    }
    details = {
        "policy_context": {
            "plan_name": "Starr Smart Health",
            "room_rate_per_day": "8000.00",
            "sum_insured": "50000.00",
            "room_type": "room",
            "admission_date": "2025-02-04",
            "diagnosis": "cataract",
            "policy_start_date": None,
        },
        "policy": {
            "citations": [citation(section) for section in ("3.1", "3.2", "4.2", "4.3", "4.4", "5.1")]
        },
        "reason_codes": [
            "POLICY_CONTEXT_UNAVAILABLE:waiting_period:initial_30_days",
            "POLICY_CONTEXT_UNAVAILABLE:waiting_period:cataract",
        ],
        "calculation_steps": [
            {
                "rule_id": "room_rent_proportion",
                "line_description": "Room rent",
                "inputs": {"billed": "8000.00", "room_rate": "8000.00", "room_limit": "500.00", "ratio": "0.0625"},
                "output": "500.00",
                "clause_ref": {"document": "smart_policy_wording.pdf", "page": 3, "section": "4.2", "quote": "Room proportion."},
            },
            {
                "rule_id": "copay",
                "line_description": "Co-pay (10%)",
                "inputs": {"allowed": "20000.00", "percent": "10"},
                "output": "18000.00",
                "clause_ref": {"document": "smart_policy_wording.pdf", "page": 3, "section": "4.4", "quote": "Co-pay."},
            },
            {
                "rule_id": "sub_limit",
                "line_description": "Cataract sub-limit",
                "inputs": {"before_cap": "50000.00", "cap": "40000.00"},
                "output": "40000.00",
                "clause_ref": {"document": "smart_policy_wording.pdf", "page": 3, "section": "4.3", "quote": "Cataract cap."},
            },
            {
                "rule_id": "exclusion",
                "line_description": "Admission kit",
                "inputs": {"billed": "1000.00"},
                "output": "0.00",
                "clause_ref": {"document": "smart_policy_wording.pdf", "page": 3, "section": "5.1", "quote": "Excluded."},
            },
        ],
    }
    view = narrative_view("CLM1", "POL1", {"decision": "partial"}, details)
    by_kind = {row["kind"]: row for row in view.policy_rows}
    assert "6.25% paid" in by_kind["room"]["detail"]
    assert "Room rent" in by_kind["room"]["detail"]
    assert "10%" in by_kind["copay"]["detail"]
    assert "₹20,000" in by_kind["copay"]["detail"]
    assert "₹40,000" in by_kind["sublimit"]["detail"]
    assert "Admission kit" in by_kind["nonpayable"]["detail"]
    assert any(row["kind"] == "waiting" and "Pending" in row["detail"] for row in view.policy_rows)
