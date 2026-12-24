from __future__ import annotations

from decimal import Decimal

import pytest

from copilot.models import BillLine


def test_bill_line_requires_finite_non_negative_decimal():
    line = BillLine("Room", Decimal("10.00"), "room")
    assert line.amount == Decimal("10.00")

    with pytest.raises(TypeError, match="finite Decimal"):
        BillLine("Room", 10.0, "room")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="finite Decimal"):
        BillLine("Room", Decimal("NaN"), "room")

    with pytest.raises(ValueError, match="negative"):
        BillLine("Room", Decimal("-1.00"), "room")
