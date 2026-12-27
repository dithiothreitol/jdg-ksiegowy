"""Testy różnic kursowych (kursowych różnic kursowych) do faktur sprzedaży.

Dane wyłącznie syntetyczne (żadnych danych prawdziwego podatnika). Obejmują: model
i wyliczenia, rejestr i migrację, ryczałt/PIT-28/ZUS/dashboard, JPK_EWP, brak wpływu
na JPK_V7M oraz CLI (`jdg fx add`, `jdg fx list`).
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pytest
from lxml import etree
from pydantic import ValidationError
from typer.testing import CliRunner

from jdg_ksiegowy.app import jpk as jpk_app
from jdg_ksiegowy.app import tax as tax_app
from jdg_ksiegowy.cli.main import cli
from jdg_ksiegowy.cli.output import STATE
from jdg_ksiegowy.fx.models import (
    FxDifference,
    amount_from_rates,
    amount_from_received,
    settlement_rate_from_received,
)
from jdg_ksiegowy.invoice.models import Buyer, Invoice, LineItem
from jdg_ksiegowy.registry.repository import FxDifferenceRepository
from jdg_ksiegowy.status.dashboard import Dashboard
from jdg_ksiegowy.tax.ewp import TNS, generate_jpk_ewp
from jdg_ksiegowy.tax.obligations import monthly_contributions, monthly_ryczalt, revenue, ryczalt
from jdg_ksiegowy.tax.pit28 import generate_pit28_report
from jdg_ksiegowy.tax.validation import validate_jpk
from jdg_ksiegowy.tax.zus import ZUSSocialMode
from tests.helpers import InvoiceRow, save_fx, save_invoice

VALID_NIP = "5260250274"  # NIP ZUS (publiczny), poprawna suma kontrolna
VALID_KSEF = "5260250274-20261105-0A1B2C-3D4E5F-6A"
runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated(isolated_db):
    from jdg_ksiegowy.config import settings

    settings.seller.ryczalt_rate = Decimal("12")
    STATE.json = None
    yield
    STATE.json = None


@pytest.fixture
def seller_valid_nip(monkeypatch):
    """NIP sprzedawcy przechodzący wzorzec XSD (konfiguracja z conftest ma NIP testowy)."""
    from jdg_ksiegowy.config import SellerConfig, settings

    monkeypatch.setenv("SELLER_NIP", VALID_NIP)
    monkeypatch.setattr(settings, "seller", SellerConfig())


def _ns(tag: str) -> str:
    return f"{{{TNS}}}{tag}"


_TS_RE = re.compile(r"(<[^<>\s]+DataWytworzeniaJPK[^>]*>)[^<]*(</)")


def _strip_ts(xml: str) -> str:
    """Usuń datę wygenerowania JPK — zmienia się między wywołaniami."""
    return _TS_RE.sub(r"\1<ts>\2", xml)


def _invoice(
    month: int, net: str, *, number: str | None = None, ksef: str | None = None
) -> Invoice:
    inv = Invoice(
        number=number or f"A1/{month:02d}/2026",
        issue_date=date(2026, month, 5),
        sale_date=date(2026, month, 5),
        payment_due=date(2026, month, 28),
        buyer=Buyer(name="Klient", nip="1111111111", address="ul. Testowa 1"),
        items=[LineItem(description="usl", unit_price_net=Decimal(net), vat_rate=Decimal("23"))],
    )
    return inv.model_copy(update={"ksef_number": ksef}) if ksef else inv


def _diff(**overrides) -> FxDifference:
    """Różnica +40,30 PLN: 3535,51 EUR × (4,4673 − 4,4559)."""
    fields: dict = {
        "invoice_number": "A1/11/2026",
        "currency": "EUR",
        "amount_fx": Decimal("3535.51"),
        "booking_rate": Decimal("4.4559"),
        "settlement_rate": Decimal("4.4673"),
        "amount_pln": Decimal("40.30"),
        "payment_date": date(2026, 11, 28),
        "ryczalt_rate": Decimal("12"),
    }
    fields.update(overrides)
    return FxDifference(**fields)


def _loss(**overrides) -> FxDifference:
    """Różnica −96,30 PLN: 1000 EUR × (4,2037 − 4,3000)."""
    fields: dict = {
        "invoice_number": "A1/10/2026",
        "currency": "EUR",
        "amount_fx": Decimal("1000"),
        "booking_rate": Decimal("4.3000"),
        "settlement_rate": Decimal("4.2037"),
        "amount_pln": Decimal("-96.30"),
        "payment_date": date(2026, 10, 30),
        "ryczalt_rate": Decimal("12"),
    }
    fields.update(overrides)
    return FxDifference(**fields)


def jdg(*args: str) -> tuple[int, dict]:
    result = runner.invoke(cli, list(args))
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        pytest.fail(f"Wyjście nie jest JSON (exit={result.exit_code}): {result.output}")
    return result.exit_code, payload


def data(*args: str) -> dict:
    code, payload = jdg(*args)
    assert code == 0 and payload["ok"], payload
    return payload["data"]


# --- model i wyliczenia --------------------------------------------------------------


class TestFxModel:
    def test_gain_from_rates_rounds_to_grosz(self):
        assert amount_from_rates(Decimal("3535.51"), Decimal("4.4559"), Decimal("4.4673")) == (
            Decimal("40.30")
        )

    def test_loss_from_rates_is_negative(self):
        assert amount_from_rates(Decimal("1000"), Decimal("4.3000"), Decimal("4.2037")) == (
            Decimal("-96.30")
        )

    def test_received_pln_mode_derives_rate_and_agrees_with_rates_mode(self):
        amount_fx, booking, received = (
            Decimal("3535.51"),
            Decimal("4.4559"),
            Decimal("15794.18"),
        )
        from_rates = amount_from_rates(amount_fx, booking, Decimal("4.4673"))
        from_received = amount_from_received(amount_fx, booking, received)
        assert from_received == from_rates == Decimal("40.30")
        derived = settlement_rate_from_received(amount_fx, received)
        assert derived.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) == Decimal("4.4673")
        assert amount_from_rates(amount_fx, booking, derived) == from_rates

    def test_model_accepts_consistent_amount_and_sign(self):
        assert _diff().amount_pln == Decimal("40.30")
        assert _loss().amount_pln == Decimal("-96.30")
        zero = _diff(settlement_rate=Decimal("4.4559"), amount_pln=Decimal("0.00"))
        assert zero.amount_pln == 0

    def test_model_rejects_amount_inconsistent_with_rates(self):
        with pytest.raises(ValidationError, match="niezgodna z kursami"):
            _diff(amount_pln=Decimal("60.00"))
        with pytest.raises(ValidationError, match="niezgodna z kursami"):
            _loss(amount_pln=Decimal("+96.30"))  # znak nie zgadza się z kierunkiem kursów

    @pytest.mark.parametrize(
        "overrides",
        [
            {"currency": "PLN"},
            {"currency": "EURO"},
            {"amount_fx": Decimal("0")},
            {"booking_rate": Decimal("-4.2")},
            {"settlement_rate": Decimal("0")},
            {"ryczalt_rate": Decimal("0")},
            {"amount_pln": Decimal("40.305")},
        ],
    )
    def test_model_rejects_invalid_fields(self, overrides):
        with pytest.raises(ValidationError):
            _diff(**overrides)

    def test_currency_is_normalised_to_upper_case(self):
        assert _diff(currency="usd").currency == "USD"


# --- rejestr i migracja --------------------------------------------------------------


class TestFxRepository:
    def test_save_and_list_round_trip_in_payment_date_order(self):
        save_invoice(
            InvoiceRow(number="A1/10/2026", issue_date=date(2026, 10, 5), total_net=Decimal("5000"))
        )
        save_invoice(
            InvoiceRow(
                number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000")
            )
        )
        loss = _loss()
        save_fx(
            loss.invoice_number,
            amount_fx=loss.amount_fx,
            booking_rate=loss.booking_rate,
            settlement_rate=loss.settlement_rate,
            payment_date=loss.payment_date,
            voucher_ref="DW R_KURS/01/10/2026",
        )
        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("3535.51"),
            booking_rate=Decimal("4.4559"),
            settlement_rate=Decimal("4.4673"),
            payment_date=date(2026, 11, 28),
            voucher_ref="DW R_KURS/01/11/2026",
        )

        got = FxDifferenceRepository().list(year=2026)
        assert [d.payment_date for d in got] == [date(2026, 10, 30), date(2026, 11, 28)]
        assert [d.amount_pln for d in got] == [Decimal("-96.30"), Decimal("40.30")]
        first = got[0]
        assert (first.currency, first.amount_fx) == ("EUR", Decimal("1000"))
        assert (first.booking_rate, first.settlement_rate) == (
            Decimal("4.3000"),
            Decimal("4.2037"),
        )
        assert first.ryczalt_rate == Decimal("12.00")
        assert first.voucher_ref == "DW R_KURS/01/10/2026"
        assert got[1].invoice_ksef_number is None

    def test_list_filters_by_year_and_month(self, sales_invoices):
        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("3535.51"),
            booking_rate=Decimal("4.4559"),
            settlement_rate=Decimal("4.4673"),
            payment_date=date(2026, 11, 28),
        )
        save_fx(
            "A1/12/2026",
            amount_fx=Decimal("1000"),
            booking_rate=Decimal("4.2000"),
            settlement_rate=Decimal("4.2500"),
            payment_date=date(2026, 12, 10),
        )
        save_fx(
            "A1/12/2026",
            amount_fx=Decimal("1000"),
            booking_rate=Decimal("4.2000"),
            settlement_rate=Decimal("4.2200"),
            payment_date=date(2027, 1, 8),
        )
        repo = FxDifferenceRepository()
        assert [d.payment_date.month for d in repo.list(year=2026)] == [11, 12]
        assert [d.amount_pln for d in repo.list(year=2026, month=12)] == [Decimal("50.00")]
        assert [d.amount_pln for d in repo.list(year=2027)] == [Decimal("20.00")]

    def test_records_ksef_number_snapshot_of_linked_invoice(self):
        save_invoice(
            InvoiceRow(
                number="A1/11/2026",
                issue_date=date(2026, 11, 5),
                total_net=Decimal("10000"),
                ksef_number=VALID_KSEF,
            )
        )
        difference = _diff(invoice_ksef_number=VALID_KSEF)
        FxDifferenceRepository().save(difference)
        assert FxDifferenceRepository().list(year=2026)[0].invoice_ksef_number == VALID_KSEF

    def test_unknown_invoice_is_rejected_by_foreign_key(self):
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError):
            FxDifferenceRepository().save(_diff(invoice_number="BRAK/1/2026"))


@pytest.fixture
def sales_invoices():
    """Faktury A1/10/2026, A1/11/2026 i A1/12/2026 (sprzedaż do różnic kursowych)."""
    save_invoice(
        InvoiceRow(number="A1/10/2026", issue_date=date(2026, 10, 5), total_net=Decimal("5000"))
    )
    save_invoice(
        InvoiceRow(number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000"))
    )
    save_invoice(
        InvoiceRow(number="A1/12/2026", issue_date=date(2026, 12, 5), total_net=Decimal("10000"))
    )


def test_migration_0003_to_0004_creates_fx_table(tmp_path):
    from sqlalchemy import create_engine, inspect

    from jdg_ksiegowy.registry import db

    engine = create_engine(f"sqlite:///{tmp_path / 'up.db'}")
    db.upgrade(engine, "0003")
    assert "fx_differences" not in inspect(engine).get_table_names()
    db.upgrade(engine)
    columns = {c["name"] for c in inspect(engine).get_columns("fx_differences")}
    assert columns == {
        "id",
        "invoice_number",
        "invoice_ksef_number",
        "currency",
        "amount_fx",
        "booking_rate",
        "settlement_rate",
        "amount_pln",
        "payment_date",
        "ryczalt_rate",
        "voucher_ref",
        "created_at",
    }
    assert inspect(engine).get_foreign_keys("fx_differences")[0]["referred_table"] == "invoices"


# --- ryczałt, PIT-28, ZUS, dashboard ------------------------------------------------


class TestRyczaltWithFx:
    def test_positive_difference_increases_revenue_base_and_tax(self):
        inv = _invoice(11, "10000")
        fx = _diff()
        assert revenue([inv], 2026, 11) == Decimal("10000.00")  # bez różnic — po staremu
        assert revenue([inv], 2026, 11, fx_differences=[fx]) == Decimal("10040.30")
        assert (revenue([inv], 2026, 10, fx_differences=[fx])) == Decimal("0")

        base = monthly_ryczalt([inv], [], 2026, 11, Decimal("12"))
        with_fx = monthly_ryczalt([inv], [], 2026, 11, Decimal("12"), fx_differences=[fx])
        assert base.base == Decimal("10000") and base.tax == Decimal("1200")
        assert with_fx.revenue == Decimal("10040.30")
        assert (with_fx.base, with_fx.tax) == (Decimal("10040"), Decimal("1205"))
        assert with_fx.base > base.base

    def test_negative_difference_decreases_base_in_same_rate_column(self):
        inv = _invoice(10, "5000")
        fx = _loss()
        with_fx = monthly_ryczalt([inv], [], 2026, 10, Decimal("12"), fx_differences=[fx])
        assert with_fx.revenue == Decimal("4903.70")
        assert with_fx.base == Decimal("4904") and with_fx.tax == Decimal("588")
        assert with_fx.rate == fx.ryczalt_rate == Decimal("12")
        # różnica wchodzi tylko do swojego miesiąca (data zapłaty)
        assert monthly_ryczalt([inv], [], 2026, 11, Decimal("12"), fx_differences=[fx]).base == 0

    def test_loss_month_floors_monthly_advance_at_zero_policy(self):
        march = _invoice(3, "100")
        fx = _loss(
            invoice_number="A1/03/2026",
            amount_fx=Decimal("5000"),
            booking_rate=Decimal("4.3000"),
            settlement_rate=Decimal("4.2000"),
            amount_pln=Decimal("-500.00"),
            payment_date=date(2026, 3, 31),
        )
        r = monthly_ryczalt([march], [], 2026, 3, Decimal("12"), fx_differences=[fx])
        assert r.revenue == Decimal("-400.00")  # strata przewyższa przychód miesiąca
        assert (r.base, r.tax) == (Decimal("0"), Decimal("0"))  # polityka: zaliczka 0

        april = _invoice(4, "1000")
        annual = ryczalt(
            revenue([march, april], 2026, fx_differences=[fx]), Decimal("0"), Decimal("12")
        )
        assert annual.revenue == Decimal("600.00")  # saldo roku: 100 + 1000 − 500
        assert (annual.base, annual.tax) == (Decimal("600"), Decimal("72"))

    def test_pit28_report_includes_difference_in_payment_month_only(self):
        save_invoice(
            InvoiceRow(
                number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000")
            )
        )
        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("3535.51"),
            booking_rate=Decimal("4.4559"),
            settlement_rate=Decimal("4.4673"),
            payment_date=date(2026, 12, 2),  # zapłata w grudniu — różnica w grudniu
        )
        report = generate_pit28_report(2026)
        months = {m.month: m for m in report.monthly}
        assert months[11].sales_net == Decimal("10000")
        assert months[12].sales_net == Decimal("40.30")
        assert report.annual_sales_net == Decimal("10040.30")
        assert report.annual_ryczalt == Decimal("1205")

    def test_pit28_loss_month_has_zero_advance_and_annual_reconciles(self):
        save_invoice(
            InvoiceRow(number="A1/03/2026", issue_date=date(2026, 3, 5), total_net=Decimal("100"))
        )
        save_invoice(
            InvoiceRow(number="A1/04/2026", issue_date=date(2026, 4, 5), total_net=Decimal("1000"))
        )
        save_fx(
            "A1/03/2026",
            amount_fx=Decimal("5000"),
            booking_rate=Decimal("4.3000"),
            settlement_rate=Decimal("4.2000"),
            payment_date=date(2026, 3, 31),
        )
        report = generate_pit28_report(2026)
        months = {m.month: m for m in report.monthly}
        assert months[3].sales_net == Decimal("-400.00")
        assert (months[3].ryczalt, months[4].ryczalt) == (Decimal("0"), Decimal("120"))
        assert report.annual_base == Decimal("600") and report.annual_ryczalt == Decimal("72")

    def test_dashboard_estimated_ryczalt_includes_differences(self):
        save_invoice(
            InvoiceRow(
                number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000")
            )
        )
        before = Dashboard(today=date(2026, 12, 15)).snapshot()
        assert before.estimated_ryczalt == Decimal("1200")

        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("1000"),
            booking_rate=Decimal("4.2000"),
            settlement_rate=Decimal("4.2500"),
            payment_date=date(2026, 11, 25),
        )
        after = Dashboard(today=date(2026, 12, 15)).snapshot()
        assert after.estimated_ryczalt == Decimal("1206")  # 10050 × 12%

    def test_health_tier_basis_includes_differences(self, seller_valid_nip):
        save_invoice(
            InvoiceRow(
                number="A1/01/2026", issue_date=date(2026, 1, 10), total_net=Decimal("30000")
            )
        )
        save_invoice(
            InvoiceRow(
                number="A1/02/2026", issue_date=date(2026, 2, 10), total_net=Decimal("29990")
            )
        )
        assert tax_app.zus(2, 2026).health == Decimal("498.35")

        save_fx(
            "A1/02/2026",
            amount_fx=Decimal("1000"),
            booking_rate=Decimal("4.2000"),
            settlement_rate=Decimal("4.2200"),
            payment_date=date(2026, 2, 20),
        )
        view = tax_app.zus(2, 2026)
        assert view.revenue_ytd == Decimal("60010.00")
        assert view.health_tier == "60 001 - 300 000 PLN"
        assert view.health == Decimal("830.58")

    def test_negative_difference_lowers_health_tier_basis(self, seller_valid_nip):
        save_invoice(
            InvoiceRow(
                number="A1/01/2026", issue_date=date(2026, 1, 10), total_net=Decimal("30500")
            )
        )
        save_invoice(
            InvoiceRow(
                number="A1/02/2026", issue_date=date(2026, 2, 10), total_net=Decimal("29600")
            )
        )
        assert tax_app.zus(2, 2026).health == Decimal("830.58")  # 60 100 — drugi próg
        save_fx(
            "A1/02/2026",
            amount_fx=Decimal("2000"),
            booking_rate=Decimal("4.3000"),
            settlement_rate=Decimal("4.2000"),
            payment_date=date(2026, 2, 20),
        )  # −200,00 PLN
        view = tax_app.zus(2, 2026)
        assert view.revenue_ytd == Decimal("59900.00")
        assert view.health_tier == "do 60 000 PLN"
        assert view.health == Decimal("498.35")

    def test_monthly_contributions_pure_function_takes_fx(self):
        invoices = [_invoice(1, "30000"), _invoice(2, "30000")]
        kw = {"social_mode": ZUSSocialMode.EMPLOYMENT, "voluntary_sickness": False}
        fx = _diff(payment_date=date(2026, 2, 20), amount_fx=Decimal("1000"),
                   booking_rate=Decimal("4.2000"), settlement_rate=Decimal("4.2200"),
                   amount_pln=Decimal("20.00"))  # fmt: skip
        without = monthly_contributions(invoices, [], 2026, 2, **kw)
        with_fx = monthly_contributions(invoices, [], 2026, 2, fx_differences=[fx], **kw)
        assert (without.revenue_ytd, without.health) == (Decimal("60000"), Decimal("498.35"))
        assert (with_fx.revenue_ytd, with_fx.health) == (Decimal("60020"), Decimal("830.58"))


# --- JPK_EWP / JPK_V7M ---------------------------------------------------------------


class TestEwpWithFx:
    def test_ewp_emits_difference_rows_with_signed_amount(self, seller_valid_nip):
        inv = _invoice(11, "10000", ksef=VALID_KSEF)
        gain = _diff(voucher_ref="DW R_KURS/01/11/2026")
        loss = _loss()
        xml = generate_jpk_ewp(
            [inv], year=2026, ryczalt_rate=Decimal("12"), fx_differences=[gain, loss]
        )
        assert validate_jpk(xml, "JPK_EWP_4").valid
        root = etree.fromstring(xml.encode("utf-8"))
        rows = root.findall(f".//{_ns('EWPWiersz')}")
        assert len(rows) == 3

        by_amount = {row.find(_ns("K_8")).text: row for row in rows}
        gain_row = by_amount["40.30"]
        assert gain_row.find(_ns("K_2")).text == "2026-11-28"  # data wpisu = data zapłaty
        assert gain_row.find(_ns("K_3")).text == "2026-11-28"  # data przychodu = data zapłaty
        assert gain_row.find(_ns("K_4")).text == "DW R_KURS/01/11/2026"
        assert gain_row.find(_ns("K_5")).text == VALID_KSEF  # z faktury powiązanej
        assert gain_row.find(_ns("K_6")).text == "PL"
        assert gain_row.find(_ns("K_7")).text == "1111111111"
        assert gain_row.find(_ns("K_9")).text == "12"  # kolumna stawki sprzedaży
        assert "A1/11/2026" in gain_row.find(_ns("K_10")).text

        loss_row = by_amount["-96.30"]
        assert loss_row.find(_ns("K_2")).text == "2026-10-30"
        assert loss_row.find(_ns("K_4")).text == "A1/10/2026"  # brak vouchera -> nr faktury
        assert loss_row.find(_ns("K_9")).text == "12"

        ctrl = root.find(f".//{_ns('EWPCtrl')}")
        assert ctrl.find(_ns("LiczbaWierszy")).text == "3"
        assert (
            ctrl.find(_ns("SumaPrzychodow")).text
            == f"{Decimal('10000') + Decimal('40.30') - Decimal('96.30'):.2f}"
        )

    def test_ewp_rows_sorted_by_income_date_with_differences_interleaved(self, seller_valid_nip):
        inv = _invoice(11, "1000")
        xml = generate_jpk_ewp(
            [inv], year=2026, ryczalt_rate=Decimal("12"), fx_differences=[_diff()]
        )
        root = etree.fromstring(xml.encode("utf-8"))
        dates = [r.find(_ns("K_3")).text for r in root.findall(f".//{_ns('EWPWiersz')}")]
        assert dates == ["2026-11-05", "2026-11-28"]
        assert [r.find(_ns("K_1")).text for r in root.findall(f".//{_ns('EWPWiersz')}")] == [
            "1",
            "2",
        ]

    def test_ewp_row_without_matching_invoice_is_still_valid(self, seller_valid_nip):
        """Różnica do faktury z poprzedniego roku: wiersz bez K_6/K_7 (opcjonalne w XSD)."""
        xml = generate_jpk_ewp(
            [],
            year=2026,
            ryczalt_rate=Decimal("12"),
            fx_differences=[_diff(invoice_ksef_number=None)],
        )
        assert validate_jpk(xml, "JPK_EWP_4").valid
        root = etree.fromstring(xml.encode("utf-8"))
        row = root.find(f".//{_ns('EWPWiersz')}")
        assert row.find(_ns("K_8")).text == "40.30"
        assert row.find(_ns("K_6")) is None and row.find(_ns("K_7")) is None

    def test_ewp_uses_difference_ryczalt_rate_and_ksef_snapshot(self, seller_valid_nip):
        difference = _diff(
            invoice_number="A1/10/2025",
            invoice_ksef_number=VALID_KSEF,
            ryczalt_rate=Decimal("8.5"),
        )
        xml = generate_jpk_ewp(
            [], year=2026, ryczalt_rate=Decimal("12"), fx_differences=[difference]
        )
        assert validate_jpk(xml, "JPK_EWP_4").valid
        root = etree.fromstring(xml.encode("utf-8"))
        row = root.find(f".//{_ns('EWPWiersz')}")
        assert row.find(_ns("K_9")).text == "8.5"
        assert row.find(_ns("K_5")).text == VALID_KSEF

    def test_ewp_rejects_difference_with_unknown_ryczalt_rate(self, seller_valid_nip):
        with pytest.raises(ValueError, match="nie jest w słowniku"):
            generate_jpk_ewp(
                [],
                year=2026,
                ryczalt_rate=Decimal("12"),
                fx_differences=[_diff(ryczalt_rate=Decimal("13"))],
            )

    def test_ewp_without_differences_is_byte_identical_to_default(self, seller_valid_nip):
        inv = _invoice(4, "1000")
        base = generate_jpk_ewp([inv], year=2026, ryczalt_rate=Decimal("12"))
        empty = generate_jpk_ewp([inv], year=2026, ryczalt_rate=Decimal("12"), fx_differences=[])
        assert _strip_ts(empty) == _strip_ts(base)
        assert "<tns:K_10>" not in base  # bez różnic ani jednego wiersza z uwagami

    def test_build_ewp_passes_differences_and_reports_fx_count(
        self, isolated_db, tmp_path, monkeypatch, seller_valid_nip
    ):
        monkeypatch.setattr(jpk_app, "DATA_DIR", tmp_path)
        save_invoice(
            InvoiceRow(
                number="A1/11/2026",
                issue_date=date(2026, 11, 5),
                total_net=Decimal("1000"),
                ksef_number=VALID_KSEF,
            )
        )
        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("3535.51"),
            booking_rate=Decimal("4.4559"),
            settlement_rate=Decimal("4.4673"),
            payment_date=date(2026, 11, 28),
            voucher_ref="DW R_KURS/01/11/2026",
        )
        result = jpk_app.build_ewp(2026)
        assert (result.fx_count, result.invoice_count) == (1, 1)
        assert result.revenue == Decimal("1040.30")
        assert result.xsd_valid
        xml = Path(result.file_path).read_text(encoding="utf-8")
        assert xml.count("<tns:EWPWiersz>") == 2
        assert "<tns:K_8>-" not in xml and "<tns:K_8>40.30</tns:K_8>" in xml


class TestVatUntouched:
    def test_jpk_v7m_output_unchanged_by_fx_differences(
        self, isolated_db, tmp_path, monkeypatch, seller_valid_nip
    ):
        monkeypatch.setattr(jpk_app, "DATA_DIR", tmp_path)
        save_invoice(
            InvoiceRow(
                number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000")
            )
        )
        before = jpk_app.build_v7m(2026, 11)
        assert before.xsd_valid
        xml_before = _strip_ts(Path(before.file_path).read_text(encoding="utf-8"))

        save_fx(
            "A1/11/2026",
            amount_fx=Decimal("1000"),
            booking_rate=Decimal("4.2000"),
            settlement_rate=Decimal("4.2500"),
            payment_date=date(2026, 11, 25),
        )
        after = jpk_app.build_v7m(2026, 11)
        assert after.xsd_valid
        xml_after = _strip_ts(Path(after.file_path).read_text(encoding="utf-8"))
        assert xml_after == xml_before  # różnice nie są podstawą opodatkowania VAT
        assert (after.sales_net, after.sales_vat) == (
            Decimal("10000"),
            Decimal("2300"),
        )
        assert (after.vat_due, after.vat_deductible, after.vat_to_pay) == (
            before.vat_due,
            before.vat_deductible,
            before.vat_to_pay,
        )


# --- CLI -----------------------------------------------------------------------------


class TestFxCli:
    def test_add_rates_mode_and_received_pln_mode_agree(self, sales_invoices):
        rates = data(
            "fx",
            "add",
            "--invoice",
            "A1/11/2026",
            "--currency",
            "eur",
            "--amount-fx",
            "3535.51",
            "--booking-rate",
            "4.4559",
            "--settlement-rate",
            "4.4673",
            "--payment-date",
            "2026-11-28",
            "--voucher-ref",
            "DW R_KURS/01/11/2026",
        )
        received = data(
            "fx",
            "add",
            "--invoice",
            "A1/11/2026",
            "--currency",
            "EUR",
            "--amount-fx",
            "3535.51",
            "--booking-rate",
            "4.4559",
            "--received-pln",
            "15794.18",
            "--payment-date",
            "2026-11-28",
        )
        assert Decimal(rates["amount_pln"]) == Decimal(received["amount_pln"]) == Decimal("40.30")
        assert rates["currency"] == "EUR" and received["currency"] == "EUR"
        assert Decimal(rates["settlement_rate"]) == Decimal("4.4673")
        assert Decimal(received["settlement_rate"]).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ) == Decimal("4.4673")
        assert rates["ryczalt_rate"] == received["ryczalt_rate"]
        assert Decimal(rates["ryczalt_rate"]) == Decimal("12")
        assert rates["voucher_ref"] == "DW R_KURS/01/11/2026"

    def test_add_rejects_both_or_neither_rate_input(self, sales_invoices):
        base = [
            "fx",
            "add",
            "--invoice",
            "A1/11/2026",
            "--currency",
            "EUR",
            "--amount-fx",
            "1000",
            "--booking-rate",
            "4.2000",
            "--payment-date",
            "2026-11-28",
        ]
        code, payload = jdg(*base)
        assert code != 0 and payload["error"]["code"] == "INVALID_INPUT"
        code, payload = jdg(*base, "--settlement-rate", "4.2500", "--received-pln", "4250")
        assert code != 0 and payload["error"]["code"] == "INVALID_INPUT"

    def test_add_rejects_unknown_invoice_and_bad_values(self, sales_invoices):
        code, payload = jdg(
            "fx", "add", "--invoice", "BRAK/1/2026", "--currency", "EUR", "--amount-fx", "1000",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-28",
        )  # fmt: skip
        assert code != 0 and payload["error"]["code"] == "NOT_FOUND"
        code, payload = jdg(
            "fx", "add", "--invoice", "A1/11/2026", "--currency", "PLN", "--amount-fx", "1000",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-28",
        )  # fmt: skip
        assert code != 0 and payload["error"]["code"] == "INVALID_INPUT"
        code, payload = jdg(
            "fx", "add", "--invoice", "A1/11/2026", "--currency", "EUR", "--amount-fx", "0",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-28",
        )  # fmt: skip
        assert code != 0 and payload["error"]["code"] == "INVALID_INPUT"

    def test_add_dry_run_does_not_save(self, sales_invoices):
        view = data(
            "fx", "add", "--invoice", "A1/11/2026", "--currency", "EUR", "--amount-fx", "1000",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-28", "--dry-run",
        )  # fmt: skip
        assert Decimal(view["amount_pln"]) == Decimal("50.00")
        assert data("fx", "list")["count"] == 0

    def test_list_groups_by_month_with_signed_totals(self, sales_invoices):
        for args in (
            ("A1/11/2026", "1000", "4.2000", "4.2500", "2026-11-28"),  # +50,00
            ("A1/10/2026", "1000", "4.3000", "4.2037", "2026-10-30"),  # −96,30
            ("A1/10/2026", "200", "4.2000", "4.2500", "2026-10-31"),  # +10,00
        ):
            invoice, amount_fx, booking, settlement, payment = args
            data(
                "fx", "add", "--invoice", invoice, "--currency", "EUR", "--amount-fx", amount_fx,
                "--booking-rate", booking, "--settlement-rate", settlement,
                "--payment-date", payment,
            )  # fmt: skip
        listing = data("fx", "list", "--year", "2026")
        assert listing["count"] == 3
        months = {m["month"]: m for m in listing["months"]}
        assert set(months) == {"2026-10", "2026-11"}
        assert months["2026-10"] == {"month": "2026-10", "count": 2, "amount_pln": "-86.30"}
        assert months["2026-11"] == {"month": "2026-11", "count": 1, "amount_pln": "50.00"}
        assert listing["total_pln"] == "-36.30"
        assert [d["amount_pln"] for d in listing["differences"]] == ["-96.30", "10.00", "50.00"]

        only_nov = data("fx", "list", "--year", "2026", "--month", "11")
        assert only_nov["count"] == 1 and only_nov["total_pln"] == "50.00"

    def test_list_human_output_renders_signed_amounts(self, sales_invoices):
        data(
            "fx", "add", "--invoice", "A1/11/2026", "--currency", "EUR", "--amount-fx", "1000",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-28",
        )  # fmt: skip
        result = runner.invoke(cli, ["--human", "fx", "list", "--year", "2026"])
        assert result.exit_code == 0
        assert "A1/11/2026" in result.stdout and "50.00" in result.stdout

    def test_pit28_cli_includes_differences(self):
        save_invoice(
            InvoiceRow(
                number="A1/11/2026", issue_date=date(2026, 11, 5), total_net=Decimal("10000")
            )
        )
        data(
            "fx", "add", "--invoice", "A1/11/2026", "--currency", "EUR", "--amount-fx", "1000",
            "--booking-rate", "4.2000", "--settlement-rate", "4.2500",
            "--payment-date", "2026-11-25",
        )  # fmt: skip
        report = data("tax", "pit28", "--year", "2026")
        assert Decimal(report["annual_sales_net"]) == Decimal("10050.00")
        assert Decimal(report["annual_ryczalt"]) == Decimal("1206")
