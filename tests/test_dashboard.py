"""Testy Dashboard: snapshot, terminy, poziomy przypomnien."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from jdg_ksiegowy.status.dashboard import Dashboard, ReminderLevel
from jdg_ksiegowy.tax import zus


@pytest.fixture(autouse=True)
def _autouse_isolated_db(isolated_db):
    """Wymuś izolację DB dla wszystkich testów w tym pliku (conftest.isolated_db)."""


def test_level_for_computes_correctly():
    assert Dashboard._level_for(-1) is ReminderLevel.OVERDUE
    assert Dashboard._level_for(0) is ReminderLevel.URGENT
    assert Dashboard._level_for(1) is ReminderLevel.URGENT
    assert Dashboard._level_for(5) is ReminderLevel.WARN
    assert Dashboard._level_for(30) is ReminderLevel.INFO


@pytest.mark.parametrize("today", [date(2026, 12, 1), date(2027, 1, 1)])
def test_new_year_warning_preserves_previous_month_estimate(today, monkeypatch):
    monkeypatch.delitem(zus.PARAMS, 2027, raising=False)
    snap = Dashboard(today=today).snapshot()
    assert snap.estimated_zus is not None
    assert any("2027" in n and "zdrowotna" in n and "społeczne" in n for n in snap.notes)


def test_missing_current_year_does_not_estimate_zero(monkeypatch):
    monkeypatch.delitem(zus.PARAMS, 2027, raising=False)
    snap = Dashboard(today=date(2027, 2, 1)).snapshot()
    assert snap.estimated_zus is None
    assert sum("2027" in n for n in snap.notes) == 1


def test_partial_zus_tables_are_checked_independently(monkeypatch):
    base = zus.params_for(2026)
    mode = zus.ZUSSocialMode.FULL
    for tiers in ((), base.health_tiers[:2], base.health_tiers[::-1]):
        monkeypatch.setitem(zus.PARAMS, 2026, replace(base, health_tiers=tiers))
        assert zus.missing_components(2026) == ["składka zdrowotna"]
        assert zus.get_social_contribution(mode, year=2026) == Decimal("1788.29")
        with pytest.raises(zus.MissingTaxParamsError, match="zdrowotnej"):
            zus.get_monthly_zus(Decimal(1), year=2026)
    monkeypatch.setitem(zus.PARAMS, 2026, replace(base, social={}))
    assert zus.missing_components(2026) == ["składki społeczne"]
    assert zus.get_monthly_zus(Decimal(1), year=2026) == Decimal("498.35")
    with pytest.raises(zus.MissingTaxParamsError, match="społecznych"):
        zus.get_social_contribution(mode, year=2026)


def test_snapshot_with_empty_db():
    snap = Dashboard(today=date(2026, 4, 17)).snapshot()
    assert snap.today == date(2026, 4, 17)
    assert snap.month_sales_net == Decimal("0")
    assert len(snap.unpaid_invoices) == 0
    assert len(snap.overdue_invoices) == 0
    # Standardowe terminy obecne (ryczalt/ZUS/VAT za marzec)
    labels = [r.label for r in snap.reminders]
    assert any("Ryczałt za 03/2026" in lb for lb in labels)
    assert any("ZUS za 03/2026" in lb for lb in labels)
    assert any("VAT + JPK_V7M za 03/2026" in lb for lb in labels)


def test_snapshot_aggregates_current_month_invoices():
    from tests.helpers import InvoiceRow, save_invoice

    save_invoice(
        InvoiceRow(
            id="i1",
            number="A1/04/2026",
            issue_date=date(2026, 4, 5),
            sale_date=date(2026, 4, 5),
            payment_due=date(2026, 4, 30),
            buyer_name="Klient",
            buyer_nip="5260250274",
            total_net=Decimal("1000"),
            total_vat=Decimal("230"),
            total_gross=Decimal("1230"),
            vat_rate=Decimal("23"),
        )
    )
    save_invoice(
        InvoiceRow(
            id="i2",
            number="A2/04/2026",
            issue_date=date(2026, 4, 10),
            sale_date=date(2026, 4, 10),
            payment_due=date(2026, 5, 10),
            buyer_name="K2",
            buyer_nip="5260250274",
            total_net=Decimal("500"),
            total_vat=Decimal("115"),
            total_gross=Decimal("615"),
            vat_rate=Decimal("23"),
        )
    )

    snap = Dashboard(today=date(2026, 4, 17)).snapshot()
    assert snap.month_sales_net == Decimal("1500")
    assert snap.month_sales_vat == Decimal("345")


def test_overdue_invoices_flagged():
    from tests.helpers import InvoiceRow, save_invoice

    save_invoice(
        InvoiceRow(
            id="i-overdue",
            number="A/03/2026",
            issue_date=date(2026, 3, 1),
            sale_date=date(2026, 3, 1),
            payment_due=date(2026, 3, 15),  # 30+ dni temu
            buyer_name="Niepunktualny",
            buyer_nip="5260250274",
            total_net=Decimal("1000"),
            total_vat=Decimal("230"),
            total_gross=Decimal("1230"),
        )
    )

    snap = Dashboard(today=date(2026, 4, 17)).snapshot()
    assert len(snap.overdue_invoices) == 1
    assert snap.overdue_invoices[0].number == "A/03/2026"
    # Reminder w liscie z level=OVERDUE
    overdue_rem = [r for r in snap.reminders if r.level is ReminderLevel.OVERDUE]
    assert any("Niepunktualny" in r.label for r in overdue_rem)


def test_upcoming_invoice_within_7_days_is_warn():
    from tests.helpers import InvoiceRow, save_invoice

    save_invoice(
        InvoiceRow(
            id="i-soon",
            number="A/04/2026",
            issue_date=date(2026, 4, 10),
            sale_date=date(2026, 4, 10),
            payment_due=date(2026, 4, 20),  # 3 dni od "today"=17
            buyer_name="Soon",
            buyer_nip="5260250274",
            total_net=Decimal("1000"),
            total_vat=Decimal("230"),
            total_gross=Decimal("1230"),
        )
    )

    snap = Dashboard(today=date(2026, 4, 17)).snapshot()
    reminders_for_inv = [r for r in snap.reminders if "A/04/2026" in r.label]
    assert len(reminders_for_inv) == 1
    assert reminders_for_inv[0].level is ReminderLevel.WARN


def test_vat_reminder_uses_sale_date_not_issue_date():
    """Usługa z maja wystawiona 1 czerwca liczy się do VAT za MAJ (art. 19a), nie czerwiec."""
    from tests.helpers import InvoiceRow, save_invoice

    save_invoice(
        InvoiceRow(
            id="i-may-service",
            number="A1/06/2026",
            issue_date=date(2026, 6, 1),
            sale_date=date(2026, 5, 31),
            payment_due=date(2026, 6, 10),
            buyer_name="GPF",
            buyer_nip="6211837525",
            total_net=Decimal("21000"),
            total_vat=Decimal("4830"),
            total_gross=Decimal("25830"),
            vat_rate=Decimal("23"),
        )
    )

    # Dashboard na 14 czerwca: poprzedni miesiac = maj. VAT reminder ma zlapac 4830.
    snap = Dashboard(today=date(2026, 6, 14)).snapshot()
    vat_rem = [r for r in snap.reminders if "VAT + JPK_V7M za 05/2026" in r.label]
    assert len(vat_rem) == 1
    assert vat_rem[0].amount == Decimal("4830")
    # Ryczalt majowy OBEJMUJE te fakture: przychod = data wykonania uslugi 31.05
    # (art. 14 ust. 1c — wczesniejsza niz wystawienie 1.06). 21000 * 12% = 2520.
    assert snap.estimated_ryczalt == Decimal("2520.00")


def test_estimated_ryczalt_uses_previous_month():
    from tests.helpers import InvoiceRow, save_invoice

    # Marzec: 10 000 netto — ryczalt 12% = 1200
    save_invoice(
        InvoiceRow(
            id="i-march",
            number="A/03/2026",
            issue_date=date(2026, 3, 15),
            sale_date=date(2026, 3, 15),
            payment_due=date(2026, 4, 1),
            buyer_name="X",
            buyer_nip="5260250274",
            total_net=Decimal("10000"),
            total_vat=Decimal("2300"),
            total_gross=Decimal("12300"),
        )
    )

    snap = Dashboard(today=date(2026, 4, 10)).snapshot()
    assert snap.estimated_ryczalt == Decimal("1200.00")
