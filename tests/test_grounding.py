from copilot.agents import grounding


def test_normalise_tokens_formats():
    toks = grounding.normalise_tokens("Billed ₹1,23,456.00, co-pay 10%, section 4.2, date 12 मार्च 2026, bill SUN/2026/91722, CLM032")
    assert "123456.00" in toks
    assert "123456" in toks
    assert "10%" in toks
    assert "§4.2" in toks
    assert "2026-03-12" in toks
    assert "SUN/2026/91722" in toks
    assert "CLM032" in toks


def test_unsupported_catches_invented():
    allowed = grounding.normalise_tokens("Payable ₹35,700.00")
    assert grounding.unsupported("Approved ₹35,700", allowed) == []
    assert "4500.00" in grounding.unsupported("Deducted ₹4,500", allowed)


def test_decision_contradiction():
    assert grounding.decision_contradiction("Partial approval of ₹35,700.", "partial") is None
    assert grounding.decision_contradiction("Partially approved: ₹35,700.00 is payable.", "partial") is None
    assert grounding.decision_contradiction("Your claim is rejected.", "partial") == "rejected"
    assert grounding.decision_contradiction("Your claim is rejected.", "approve") == "rejected"


def test_claimant_safe():
    assert grounding.claimant_safe("Please share a clearer scan.") == []
    assert "fraud" in grounding.claimant_safe("Possible fraud detected.")
    assert "CLM032" in grounding.claimant_safe("Matches CLM032.")
    assert "DUPLICATE_BILL" in grounding.claimant_safe("Flag: DUPLICATE_BILL")
    assert "Naveen Iyer" in grounding.claimant_safe("Dear Naveen Iyer", member_name="Naveen Iyer")
