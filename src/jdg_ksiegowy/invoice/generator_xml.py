"""Generator XML FA(3) dla KSeF 2.0 — oparty o ksef2 SDK InvoiceBuilder.

FA(3) obowiazuje od 1.02.2026 (KSeF 2.0). Schemat CRD: wzor/2025/06/25/13775/.
Generacja przez SDK gwarantuje zgodnosc z XSD i semantyka MF.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from ksef2.fa3 import InvoiceBuilder, SaleCategory
from lxml import etree

from jdg_ksiegowy.config import settings
from jdg_ksiegowy.invoice.models import (
    Buyer,
    Invoice,
    InvoiceKind,
    LineItem,
    is_article_100_service,
)

FA3_NS = "http://crd.gov.pl/wzor/2025/06/25/13775/"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

SYSTEM_INFO = "JDG-Ksiegowy/1.0"


def _split_address(address: str) -> tuple[str, str | None]:
    """Rozdziel adres na (AdresL1, AdresL2) po ostatnim przecinku."""
    parts = address.rsplit(", ", 1)
    return (parts[0], parts[1] if len(parts) > 1 else None)


_CODE_CATEGORY = {
    "0": SaleCategory.ZERO_DOMESTIC,  # "0 KR"
    "0_WDT": SaleCategory.ZERO_WDT,  # "0 WDT"
    "0_EXP": SaleCategory.ZERO_EXPORT,  # "0 EX"
    "ZW": SaleCategory.EXEMPT,  # "zw"
}


def _vat_args(item: LineItem, buyer: Buyer) -> dict[str, object]:
    """Stawka albo kategoria sprzedazy FA(3) (P_12) — spojnie z polami K_* w JPK_V7M."""
    if item.vat_code == "NP":
        article_100 = is_article_100_service(buyer.country_code)
        return {
            "sale_category": SaleCategory.OUT_OF_SCOPE_ARTICLE_100  # "np II"
            if article_100
            else SaleCategory.OUT_OF_SCOPE_OUTSIDE_TERRITORY  # "np I"
        }
    if item.vat_code:
        return {"sale_category": _CODE_CATEGORY[item.vat_code]}
    return {"vat_rate": str(int(item.vat_rate))}


def _apply_seller(builder: InvoiceBuilder) -> InvoiceBuilder:
    seller = settings.seller
    l1, l2 = _split_address(seller.address)
    return builder.seller(
        name=seller.name,
        country_code="PL",
        address_line_1=l1,
        address_line_2=l2,
        tax_id=seller.nip,
    )


def _apply_buyer(builder: InvoiceBuilder, buyer: Buyer) -> InvoiceBuilder:
    l1, l2 = _split_address(buyer.address)
    kwargs: dict = dict(
        name=buyer.name,
        country_code=buyer.country_code,
        address_line_1=l1,
        address_line_2=l2,
    )
    if buyer.country_code == "PL" and buyer.nip:
        kwargs["tax_id"] = buyer.nip
    elif buyer.eu_vat_number:
        kwargs["eu_vat_id"] = buyer.eu_vat_number
    return builder.buyer(**kwargs)


def _apply_rows(std_body, items: list[LineItem], buyer: Buyer):
    rows = std_body.rows()
    for item in items:
        rows = rows.add_line(
            name=item.description,
            quantity=item.quantity,
            unit_price_net=item.unit_price_net,
            unit_of_measure=item.unit,
            **_vat_args(item, buyer),
        )
    return rows.done()


def _apply_payment(std_body, invoice: Invoice):
    """Platnosc FA(3): karta (juz zaplacona w dniu `paid_at`) albo przelew z terminem i kontem."""
    if invoice.payment_method == "card":
        card = std_body.payment().via("card")
        return (card.already_paid(invoice.paid_at.date()) if invoice.paid_at else card).done()
    seller = settings.seller
    pay = std_body.payment().due_on(invoice.payment_due).via("bank_transfer").unpaid()
    if seller.bank_account_raw:
        pay = pay.bank_account(
            account_number=seller.bank_account_raw,
            bank_name=seller.bank_name or None,
        )
    return pay.done()


def generate_invoice_xml(invoice: Invoice) -> str:
    """XML FA(3) faktury: podstawowej (VAT) albo korygujacej (KOR)."""
    if invoice.kind is InvoiceKind.KOR:
        return _correction_xml(invoice)
    builder = InvoiceBuilder().header(system_info=SYSTEM_INFO)
    builder = _apply_seller(builder)
    builder = _apply_buyer(builder, invoice.buyer)

    std = (
        builder.standard()
        .invoice_number(invoice.number)
        .issue_date(invoice.issue_date)
        .currency("PLN")
    )
    # FA(3): date_of_supply (P_6) i billing_period (OkresFa) wykluczaja sie.
    if invoice.period_from and invoice.period_to:
        std = std.billing_period(period_start=invoice.period_from, period_end=invoice.period_to)
    else:
        std = std.date_of_supply(invoice.sale_date)
    std = _apply_rows(std, invoice.items, invoice.buyer)
    std = _apply_payment(std, invoice)
    return std.done().to_xml()


def _correction_xml(correction: Invoice) -> str:
    """FA(3) rodzaju KOR: pozycje roznicowe, dane faktury korygowanej, przyczyna."""
    if not correction.corrected_number or not correction.corrected_issue_date:
        raise ValueError("Korekta wymaga numeru i daty wystawienia faktury korygowanej")
    builder = InvoiceBuilder().header(system_info=SYSTEM_INFO)
    builder = _apply_seller(builder)
    builder = _apply_buyer(builder, correction.buyer)
    cor = (
        builder.correction()
        .invoice_number(correction.number)
        .issue_date(correction.issue_date)
        .date_of_supply(correction.issue_date)
        .currency("PLN")
    )
    cor = (
        cor.correction()
        .reason(correction.correction_reason or "Korekta")
        .add_corrected_invoice(
            issue_date=correction.corrected_issue_date,
            invoice_number=correction.corrected_number,
            ksef_id=correction.corrected_ksef_number,
            outside_ksef=correction.corrected_ksef_number is None,
        )
        .done()
    )
    cor = _apply_rows(cor, correction.items, correction.buyer)
    cor = _apply_payment(cor, correction)
    return cor.done().to_xml()


def content_digest(xml: bytes) -> str:
    """Porównanie z nowo wygenerowanym FA(3) pomija wyłącznie czas wygenerowania."""
    root = etree.fromstring(xml)
    timestamp = root.find("{*}Naglowek/{*}DataWytworzeniaFa")
    if timestamp is not None:
        timestamp.text = ""
    return sha256(etree.tostring(root)).hexdigest()


def read_verified_xml(inv: Invoice) -> bytes:
    """Wysyłka i QR korzystają z tych samych sprawdzonych bajtów."""
    if not inv.xml_path or not Path(inv.xml_path).is_file():
        raise FileNotFoundError(f"Brak pliku XML FA(3) faktury {inv.number}")
    xml = Path(inv.xml_path).read_bytes()
    if inv.xml_sha256 and sha256(xml).hexdigest() != inv.xml_sha256:
        raise ValueError(f"Plik XML faktury {inv.number} zmienił się po zapisie.")
    try:
        root = etree.fromstring(xml)
        if root.findtext(".//{*}P_2") != inv.number:
            raise ValueError(f"Plik {inv.xml_path} nie zawiera faktury {inv.number} (P_2)")
        if root.findtext("{*}Podmiot1/{*}DaneIdentyfikacyjne/{*}NIP") != settings.seller.nip:
            raise ValueError(f"NIP sprzedawcy w XML faktury {inv.number} jest inny.")
        if not inv.xml_sha256 or inv.external_id:
            expected = generate_invoice_xml(inv).encode("utf-8")
            if content_digest(xml) != content_digest(expected):
                raise ValueError(f"XML faktury {inv.number} różni się od danych rejestru.")
    except etree.XMLSyntaxError as e:
        raise ValueError(f"Nie można zweryfikować XML faktury {inv.number}.") from e
    return xml


def save_invoice_xml(invoice: Invoice, output_path: Path) -> Path:
    """Wygeneruj i zapisz XML FA(3) do pliku."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(generate_invoice_xml(invoice), encoding="utf-8")
    return output_path


def validate_xml_against_xsd(xml_path: Path, xsd_path: Path) -> tuple[bool, list[str]]:
    """Waliduj XML faktury wobec schematu XSD FA(3).

    Returns:
        (is_valid, list_of_errors)
    """
    try:
        xsd_doc = etree.parse(str(xsd_path))
        schema = etree.XMLSchema(xsd_doc)
        xml_doc = etree.parse(str(xml_path))
        is_valid = schema.validate(xml_doc)
        errors = [str(e) for e in schema.error_log]
        return is_valid, errors
    except etree.XMLSyntaxError as e:
        return False, [f"XML syntax error: {e}"]
