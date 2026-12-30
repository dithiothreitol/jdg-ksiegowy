"""Metoda kasowa sprzedawcy: VAT z faktury zakupu odlicza sie dopiero po zaplacie."""

from datetime import date
from decimal import Decimal

import pytest

from jdg_ksiegowy.app import expenses as app
from jdg_ksiegowy.app import jpk as jpk_app
from jdg_ksiegowy.app.errors import InvalidInputError, NotFoundError
from jdg_ksiegowy.registry.repository import ExpenseRepository
from jdg_ksiegowy.tax.vat_period import VatLedger

SEPTEMBER, OCTOBER = (2026, 9), (2026, 10)


@pytest.fixture(autouse=True)
def _env(isolated_db, monkeypatch, tmp_path):
    from jdg_ksiegowy.config import SellerConfig, settings

    monkeypatch.setenv("SELLER_NIP", "5260250274")
    monkeypatch.setattr(settings, "seller", SellerConfig())
    monkeypatch.setattr(jpk_app, "DATA_DIR", tmp_path / "data")


def _add(**over) -> app.ExpenseView:
    base = {
        "seller_name": "Biuro",
        "seller_nip": "5261040567",
        "document_number": "FV/9",
        "issue_date": date(2026, 9, 30),
        "net": Decimal("190"),
        "vat": Decimal("43.70"),
        "cash_method": True,
    }
    return app.add_expense(app.AddExpenseInput(**{**base, **over}))


def test_vat_is_deducted_in_the_month_of_payment():
    expense = _add()
    assert expense.vat_date is None
    ledger = VatLedger.load()
    assert ledger.expenses_in(SEPTEMBER) == [] and ledger.settlement(OCTOBER).naliczony == 0
    september = jpk_app.build_v7m(*SEPTEMBER)
    assert (september.expense_count, september.awaiting_payment) == (0, [expense.id])

    paid = app.pay_expense(expense.id, date(2026, 10, 18))
    assert (paid.receive_date, paid.vat_date) == (date(2026, 9, 30), date(2026, 10, 18))
    october = jpk_app.build_v7m(*OCTOBER)
    assert (october.expense_count, october.vat_surplus) == (1, Decimal("44"))
    assert october.awaiting_payment == [] and october.xsd_valid
    assert jpk_app.build_v7m(*SEPTEMBER).expense_count == 0


def test_invoice_received_after_payment_is_deducted_when_received():
    expense = _add(receive_date=date(2026, 10, 2), paid_on=date(2026, 9, 30))
    assert expense.vat_date == date(2026, 10, 2)


def test_regular_invoice_is_deducted_when_received_and_has_no_payment():
    expense = _add(cash_method=False)
    assert expense.vat_date == date(2026, 9, 30)
    with pytest.raises(InvalidInputError, match="metodą kasową"):
        app.pay_expense(expense.id)
    with pytest.raises(InvalidInputError, match="metody kasowej"):
        _add(cash_method=False, paid_on=date(2026, 10, 1))
    with pytest.raises(NotFoundError):
        app.pay_expense("brak")
    assert ExpenseRepository().get(expense.id).paid_on is None
