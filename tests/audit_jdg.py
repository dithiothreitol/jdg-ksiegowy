"""Próby B14 i B15. Uruchom przez pytest tests/audit_jdg.py -q -s.

Po uzupełnieniu tabel 2027 zastąp blokadę testami nowych progów.
"""

import tracemalloc
from datetime import date
from decimal import Decimal
from statistics import median
from time import perf_counter

import pytest

from jdg_ksiegowy.app import tax
from jdg_ksiegowy.app.errors import ConfigMissingError
from jdg_ksiegowy.tax.jpk import period_fields, settle_vat
from jdg_ksiegowy.tax.vat_period import VatLedger
from jdg_ksiegowy.tax.zus import ZUSSocialMode, get_monthly_zus, get_social_contribution
from tests.helpers import ExpenseRow, InvoiceRow


@pytest.mark.parametrize("months", [1, 12, 120])
def test_b14_vat_profile(months):
    """Stała liczba dokumentów. Pomiar samej kalkulacji po załadowaniu danych."""

    class Counted(list):
        visited = 0

        def __iter__(self):
            for value in super().__iter__():
                self.visited += 1
                yield value

    sales, costs = Counted(), Counted()
    expected, carry = {}, Decimal(0)
    for i in range(months):
        day = date(2016 + i // 12, 1 + i % 12, 1)
        count = 5000 // months + int(i < 5000 % months)
        row = InvoiceRow(f"TEST/{i}", day, Decimal(100)).to_domain()
        price = Decimal(250 if i % 3 == 0 else 10)
        expense = ExpenseRow(day, price, price * Decimal("0.23")).to_domain()
        group, receipts = [row] * count, [expense] * count
        sales.extend(group)
        costs.extend(receipts)
        result = settle_vat(period_fields(group, receipts), receipts, carry)
        expected[day.year, day.month] = result.to_pay
        carry = result.nadwyzka

    ledger = VatLedger(sales, costs, {})
    end = (2016 + months // 12, 1 + months % 12)
    assert ledger.due_history(end) == expected
    assert sales.visited + costs.visited == 10_000
    elapsed = []
    for _ in range(5):
        sales.visited = costs.visited = 0
        start = perf_counter()
        actual = ledger.carry_forward(end)
        elapsed.append(perf_counter() - start)
        assert actual == carry
        assert sales.visited + costs.visited == 10_000
    tracemalloc.start()
    try:
        assert ledger.carry_forward(end) == carry
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(f"B14 {months}m {median(elapsed) * 1000:.1f} ms, {peak / 1024:.1f} KiB")


def test_b15_zus_2026_reference_values_and_2027_guard(isolated_db):
    for revenue, expected in (
        ("60000", "498.35"),
        ("60000.01", "830.58"),
        ("300000", "830.58"),
        ("300000.01", "1495.04"),
    ):
        assert get_monthly_zus(Decimal(revenue), year=2026) == Decimal(expected)
    for mode, low, high in (
        (ZUSSocialMode.FULL, "1788.29", "1926.76"),
        (ZUSSocialMode.SMALL_ZUS, "420.86", "456.18"),
    ):
        assert get_social_contribution(mode, False, year=2026) == Decimal(low)
        assert get_social_contribution(mode, True, year=2026) == Decimal(high)
    with pytest.raises(ConfigMissingError, match="2027"):
        tax.zus(1, 2027)
