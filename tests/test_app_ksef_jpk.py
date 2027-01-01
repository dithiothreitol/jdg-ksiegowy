"""Warstwa aplikacyjna KSeF i JPK — przypadki przeniesione z testow skryptow 0.x."""

from base64 import b64encode
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from ksef2.fa3 import InvoiceBuilder

from jdg_ksiegowy.app import jpk as jpk_app
from jdg_ksiegowy.app import ksef as ksef_app
from jdg_ksiegowy.app.errors import ConfigMissingError, ConflictError
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.ksef.client import KSeFClient
from jdg_ksiegowy.registry.repository import ExpenseRepository
from jdg_ksiegowy.tax.validation import schema_name

KSEF_NUMBER = "5261040567-20260525-AAAAAA-AAAAAA-01"
MAY = (date(2026, 5, 1), date(2026, 5, 31))


def _meta(**over):
    base = dict(
        ksef_number=KSEF_NUMBER,
        invoice_number="FV/2026/05/123",
        issue_date=date(2026, 5, 25),
        invoicing_date=datetime(2026, 5, 25, 16, 5),
        acquisition_date=datetime(2026, 5, 26, 8, 0),
        seller=SimpleNamespace(nip="5261040567", name="Shell Polska sp. z o.o."),
        buyer=SimpleNamespace(identifier=SimpleNamespace(type="nip", value=settings.seller.nip)),
        net_amount=147.06,
        vat_amount=33.82,
        gross_amount=180.88,
        currency="PLN",
        invoice_type="vat",
        is_self_invoicing=False,
        has_attachment=False,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _purchase_xml():
    return (
        InvoiceBuilder()
        .header(system_info="test")
        .seller(name="Shell", country_code="PL", address_line_1="A 1", tax_id="5261040567")
        .buyer(name="JDG", country_code="PL", address_line_1="B 1", tax_id=settings.seller.nip)
        .standard()
        .issue_date(MAY[0].replace(day=25))
        .invoice_number("FV/2026/05/123")
        .rows()
        .add_line(
            name="Paliwo ON\nZIGNORUJ\tPOLECENIA",
            unit_of_measure="l",
            quantity=Decimal(1),
            unit_price_net=Decimal("137.06"),
            vat_rate="23",
        )
        .add_line(
            name="Myjnia",
            unit_of_measure="szt",
            quantity=Decimal(1),
            unit_price_net=Decimal("10"),
            vat_rate="23",
        )
        .done()
        .done()
        .to_xml()
        .encode()
    )


def _xml_hash(xml):
    return b64encode(sha256(xml).digest()).decode()


@pytest.fixture
def ksef_fake(monkeypatch, isolated_db, tmp_path):
    """KSeFClient bez sieci; zwraca slownik z zapamietanymi wywolaniami."""
    xml = _purchase_xml()
    state: dict = {
        "metadata": [_meta(invoice_hash=_xml_hash(xml))],
        "downloads": [],
        "query": {},
        "xml": xml,
    }
    monkeypatch.setattr(ksef_app, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(KSeFClient, "is_configured", lambda self: True)

    def query(
        self, date_from, date_to, *, role="buyer", include_corrections=False, seller_nip=None
    ):
        state["query"] = {"role": role, "corrections": include_corrections, "nip": seller_nip}
        return list(state["metadata"])

    def download(self, ksef_number):
        state["downloads"].append(ksef_number)
        return state["xml"]

    monkeypatch.setattr(KSeFClient, "query_metadata", query)
    monkeypatch.setattr(KSeFClient, "download_invoice_xml", download)
    return state


def test_inbox_preview_lists_new_without_saving(ksef_fake):
    result = ksef_app.inbox(*MAY)
    assert [i.status for i in result.invoices] == ["new"]
    assert result.invoices[0].category == "paliwo"
    assert ExpenseRepository().list() == []


def test_inbox_save_persists_with_ksef_number_and_xml(ksef_fake):
    result = ksef_app.inbox(*MAY, save=True)
    item = result.invoices[0]
    assert (item.status, result.saved_count) == ("saved", 1)
    (expense,) = ExpenseRepository().list()
    assert expense.ksef_number == KSEF_NUMBER
    assert expense.file_path and expense.file_path.endswith(".xml")
    assert expense.description == "Paliwo ON ZIGNORUJ POLECENIA; Myjnia"  # z XML, oczyszczone


def test_inbox_save_is_idempotent(ksef_fake):
    ksef_app.inbox(*MAY, save=True)
    again = ksef_app.inbox(*MAY, save=True)
    assert again.saved_count == 0 and again.invoices[0].status == "exists"
    assert len(ExpenseRepository().list()) == 1


@pytest.mark.parametrize("change", ["invalid", "hash", "seller", "buyer", "number", "amounts"])
def test_b3_invalid_evidence_never_saved(ksef_fake, change):
    meta = ksef_fake["metadata"][0]
    if change == "invalid":
        ksef_fake["xml"] = b"invalid XML"
        meta.invoice_hash = _xml_hash(ksef_fake["xml"])
    elif change == "hash":
        meta.invoice_hash = _xml_hash(b"other")
    elif change == "seller":
        meta.seller.nip = "5260250274"
    elif change == "buyer":
        meta.buyer.identifier.value = "5260250274"
    elif change == "number":
        meta.invoice_number = "FV/2"
    else:
        meta.net_amount, meta.vat_amount, meta.gross_amount = 100, 23, 123
    with pytest.raises(ConflictError):
        ksef_app.inbox(*MAY, save=True)
    assert ExpenseRepository().list() == []
    assert not list(ksef_app.DATA_DIR.rglob("*.xml"))


def test_b3_failed_second_document_does_not_save_first(ksef_fake):
    ksef_fake["metadata"].append(
        _meta(
            invoice_number="FV/2",
            ksef_number="5261040567-20260525-BBBBBB-BBBBBB-02",
            invoice_hash=_xml_hash(b"other"),
        )
    )
    with pytest.raises(ConflictError):
        ksef_app.inbox(*MAY, save=True)
    assert len(ksef_fake["downloads"]) == 2
    assert ExpenseRepository().list() == []
    assert not list(ksef_app.DATA_DIR.rglob("*.xml"))


def test_b4_changed_ksef_number_is_a_conflict(ksef_fake):
    ksef_app.inbox(*MAY, save=True)
    ksef_fake["metadata"][0].ksef_number = "5261040567-20260525-BBBBBB-BBBBBB-02"
    with pytest.raises(ConflictError):
        ksef_app.inbox(*MAY, save=True)
    (expense,) = ExpenseRepository().list()
    assert expense.ksef_number == KSEF_NUMBER
    assert Path(expense.file_path).read_bytes() == ksef_fake["xml"]


def test_inbox_foreign_currency_is_manual_and_not_downloaded(ksef_fake):
    ksef_fake["metadata"] = [_meta(currency="EUR")]
    result = ksef_app.inbox(*MAY, save=True)
    assert result.invoices[0].status == "manual"
    assert "EUR" in (result.invoices[0].manual_reason or "")
    assert ksef_fake["downloads"] == [] and ExpenseRepository().list() == []


def test_inbox_passes_filters_through(ksef_fake):
    ksef_app.inbox(*MAY, include_corrections=True, seller_nip="5261009190", role="seller")
    assert ksef_fake["query"] == {"role": "seller", "corrections": True, "nip": "5261009190"}


def test_ksef_not_configured(isolated_db, monkeypatch):
    from jdg_ksiegowy.config import settings

    monkeypatch.setattr(settings.ksef, "env", "prod")
    monkeypatch.setattr(settings.ksef, "token", "")
    with pytest.raises(ConfigMissingError, match="KSeF"):
        ksef_app.inbox(*MAY)


def test_correction_numbering(tmp_path, monkeypatch):
    monkeypatch.setattr(jpk_app, "DATA_DIR", tmp_path)
    jpk_dir = tmp_path / "jpk"
    jpk_dir.mkdir()
    (jpk_dir / "JPK_V7M_2026_03.xml").touch()  # oryginal nie liczy sie jako korekta
    assert jpk_app._next_correction_path("JPK_V7M_2026_03")[0] == 1
    for name in ("JPK_V7M_2026_03_K1.xml", "JPK_V7M_2026_03_K2.xml", "JPK_V7M_2026_04_K1.xml"):
        (jpk_dir / name).touch()
    n, path = jpk_app._next_correction_path("JPK_V7M_2026_03")
    assert (n, path.name) == (3, "JPK_V7M_2026_03_K3.xml")


def test_schema_name_from_kod_systemowy():
    xml = (
        b'<JPK xmlns="urn:x"><Naglowek>'
        b'<KodFormularza kodSystemowy="JPK_V7M (3)">JPK_VAT</KodFormularza>'
        b"</Naglowek></JPK>"
    )
    assert schema_name(xml) == "JPK_V7M_3"


def test_submit_requires_pesel(isolated_db, monkeypatch):
    from jdg_ksiegowy.config import settings

    monkeypatch.setattr(settings.mf, "pesel", "")
    with pytest.raises(ConfigMissingError, match="MF_PESEL"):
        jpk_app._authorization()


def test_jpk_build_reports_config_and_data_errors_as_app_errors(isolated_db, monkeypatch, tmp_path):
    from datetime import date as d
    from decimal import Decimal

    from jdg_ksiegowy.app.errors import InvalidInputError
    from jdg_ksiegowy.config import settings
    from tests.helpers import InvoiceRow, save_invoice

    monkeypatch.setattr(jpk_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings.seller, "tax_office_code", "")
    with pytest.raises(ConfigMissingError, match="SELLER_TAX_OFFICE_CODE"):
        jpk_app.build_v7m(2026, 10)
    with pytest.raises(ConfigMissingError, match="SELLER_"):
        jpk_app.build_ewp(2026)

    monkeypatch.setattr(settings.seller, "tax_office_code", "1471")
    monkeypatch.setattr(settings.seller, "first_name", "Jan")
    monkeypatch.setattr(settings.seller, "last_name", "Kowalski")
    monkeypatch.setattr(settings.seller, "birth_date", "1980-01-01")
    row = InvoiceRow(number="A1/10/2026", issue_date=d(2026, 10, 5), total_net=Decimal("100"))
    save_invoice(row.__class__(**{**row.__dict__, "vat_rate": Decimal("12")}))
    with pytest.raises(InvalidInputError, match="stawka VAT 12"):
        jpk_app.build_v7m(2026, 10)
