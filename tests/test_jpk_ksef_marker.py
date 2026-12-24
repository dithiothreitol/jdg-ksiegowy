"""JPK_V7M a brak numeru KSeF: BFK tylko dla faktur poza KSeF, inaczej budowa staje."""

from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from jdg_ksiegowy.app import invoices as invoices_app
from jdg_ksiegowy.app import jpk as jpk_app
from jdg_ksiegowy.app.errors import ConflictError
from jdg_ksiegowy.registry.repository import InvoiceRepository
from tests.helpers import ExpenseRow, save_expense

JAN = date(2027, 1, 29)
KSEF = "5260250274-20270129-0A1B2C-3D4E5F-6A"


@pytest.fixture(autouse=True)
def _seller(isolated_db, monkeypatch, tmp_path):
    from jdg_ksiegowy.config import SellerConfig, settings

    monkeypatch.setenv("SELLER_NIP", "5260250274")
    monkeypatch.setattr(settings, "seller", SellerConfig())
    for module in (invoices_app, jpk_app):
        monkeypatch.setattr(module, "DATA_DIR", tmp_path / "data")


def _issue(issue_date: date = JAN, **kw) -> str:
    base = {
        "buyer_nip": "1132191233",
        "buyer_name": "Klient",
        "buyer_address": "ul. B 2, 00-950 Warszawa",
        "net": Decimal("100"),
        "description": "Usluga",
        "issue_date": issue_date,
    }
    return invoices_app.issue_invoice(invoices_app.IssueInvoiceInput(**{**base, **kw})).number


def _sent(number: str, ksef_number: str | None) -> None:
    InvoiceRepository().mark_sent_ksef(number, reference="REF-1", ksef_number=ksef_number)


def _markers(path: str, row: str = "SprzedazWiersz") -> list[str]:
    root = etree.parse(path).getroot()
    return [
        tag
        for w in root.iter(f"{{*}}{row}")
        for tag in ("NrKSeF", "OFF", "BFK", "DI")
        if w.find(f"{{*}}{tag}") is not None
    ]


@pytest.mark.parametrize("correction", [False, True])
def test_unsent_invoice_stops_build_and_writes_no_file(correction, tmp_path):
    number = _issue()
    with pytest.raises(ConflictError, match="BFK") as e:
        jpk_app.build_v7m(2027, 1, correction=correction)
    assert e.value.details == {"invoices": [number]}
    assert "jdg ksef send" in e.value.hint and "OFF" in e.value.hint and "DI" in e.value.hint
    assert not list((tmp_path / "data").rglob("JPK_V7M*"))


def test_all_missing_numbers_are_listed():
    numbers = [_issue(), _issue()]
    with pytest.raises(ConflictError) as e:
        jpk_app.build_v7m(2027, 1)
    assert e.value.details == {"invoices": sorted(numbers)}


def test_invoice_with_ksef_number_builds():
    _sent(_issue(), KSEF)
    built = jpk_app.build_v7m(2027, 1)
    assert built.xsd_valid and built.warnings == []
    assert _markers(built.file_path) == ["NrKSeF"]


def test_pending_ksef_number_stops_build_even_in_2026():
    _sent(_issue(date(2026, 10, 15)), None)
    with pytest.raises(ConflictError, match="bez numeru KSeF"):
        jpk_app.build_v7m(2026, 10)


def test_consumer_invoice_outside_ksef_is_bfk():
    _issue(buyer_nip="")
    built = jpk_app.build_v7m(2027, 1)
    assert built.xsd_valid and built.warnings == []
    assert _markers(built.file_path) == ["BFK"]


def test_foreign_buyer_without_vat_number_is_not_a_consumer():
    _issue(buyer_nip="", buyer_country="US")
    with pytest.raises(ConflictError):
        jpk_app.build_v7m(2027, 1)


def test_exemption_until_end_of_2026_builds_with_warning():
    number = _issue(date(2026, 12, 31))
    built = jpk_app.build_v7m(2026, 12)
    assert _markers(built.file_path) == ["BFK"]
    assert len(built.warnings) == 1 and number in built.warnings[0]


def test_domestic_purchase_without_number_warns():
    amounts = {"issue_date": JAN, "total_net": Decimal("100"), "total_vat": Decimal("23")}
    save_expense(ExpenseRow(**amounts, document_number="FV/1"))
    save_expense(ExpenseRow(**amounts, document_number="FV/2", vat_deduction_pct=Decimal("0")))
    built = jpk_app.build_v7m(2027, 1)
    assert built.xsd_valid and _markers(built.file_path, "ZakupWiersz") == ["BFK"]
    assert len(built.warnings) == 1
    assert "FV/1" in built.warnings[0] and "FV/2" not in built.warnings[0]
