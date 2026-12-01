"""Faktura z gry -> faktura jdg: nabywca, pozycje i kwoty (VAT liczony od netto, jak w jdg).

Gra podaje kwoty brutto z VAT w srodku. jdg liczy VAT od netto osobno dla kazdej pozycji, wiec
dla pozycji szukamy ceny netto, przy ktorej brutto jdg jest dokladnie takie jak w grze: start
od round(brutto / (1 + stawka), 2), potem +-1 i +-2 grosze. Brutto rosnie z netto scisle, wiec
pasuje co najwyzej jedna cena. Gdy nie pasuje zadna (np. 899,00 zl przy 23%), faktury nie
wystawiamy: wymaga metody od brutto (art. 106e ust. 7-8 ustawy o VAT), ktorej jdg nie ma.
"""

from __future__ import annotations

import re
from decimal import Decimal

from jdg_ksiegowy.invoice.models import Buyer, Invoice, LineItem
from jdg_ksiegowy.powiatowka.client import GameBuyer, GameItem
from jdg_ksiegowy.validators import validate_nip

ZERO = Decimal("0")
CENT = Decimal("0.01")
PRICE_STEP = Decimal("0.00000001")  # cena jednostkowa w FA(3): do 8 miejsc po przecinku
NET_STEPS = (0, -1, 1, -2, 2)  # grosze od punktu startowego
RATES = (23, 8, 5)  # stawki krajowe obslugiwane w JPK_V7M jdg

GROSS_METHOD = (
    "Kwoty {gross} zł brutto ({what}, VAT {rate}%) nie da się uzyskać, licząc VAT od netto "
    "jak jdg. Taka faktura wymaga metody od brutto (art. 106e ust. 7–8 ustawy o VAT) — "
    "wystaw ją ręcznie."
)

Key = tuple[str, str, int]  # pozycja korekty: (nazwa, jednostka, stawka)


class NotIssuableError(ValueError):
    """Faktury z gry nie da sie wystawic automatycznie; komunikat trafia do operatora gry."""


def pln(grosze: int) -> Decimal:
    return (Decimal(grosze) / 100).quantize(CENT)


def zl(amount: Decimal) -> str:
    """Kwota do komunikatu po polsku: 899,00."""
    return f"{amount:.2f}".replace(".", ",")


def unit_price_for(
    gross: Decimal, rate: Decimal, quantity: Decimal = Decimal("1")
) -> Decimal | None:
    """Cena jednostkowa netto, przy ktorej pozycja jdg ma dokladnie `gross` brutto; None — brak."""
    start = round(gross * 100 / (100 + rate), 2)
    for step in NET_STEPS:
        net = start + step * CENT
        price = net if quantity == 1 else (net / quantity).quantize(PRICE_STEP)
        line = LineItem(description="-", quantity=quantity, unit_price_net=price, vat_rate=rate)
        if line.net_value == net and line.gross_value == gross:
            return price
    return None


def line_for(name: str, unit: str, quantity: Decimal, gross: Decimal, rate: int) -> LineItem:
    """Pozycja jdg o brutto rownym kwocie z gry albo NotIssuableError."""
    if rate not in RATES:
        raise NotIssuableError(f"Stawka VAT {rate}% w pozycji „{name}” — jdg obsługuje 23, 8 i 5%.")
    price = unit_price_for(gross, Decimal(rate), quantity)
    if price is None:
        raise NotIssuableError(
            GROSS_METHOD.format(gross=zl(gross), what=f"pozycja „{name}”", rate=rate)
        )
    return LineItem(
        description=name,
        quantity=quantity,
        unit=unit,
        unit_price_net=price,
        vat_rate=Decimal(rate),
    )


def invoice_lines(items: list[GameItem]) -> list[LineItem]:
    if not items:
        raise NotIssuableError("Faktura bez pozycji.")
    return [line_for(i.name, i.unit, i.quantity, pln(i.gross), i.rate) for i in items]


def buyer_of(buyer: GameBuyer) -> Buyer:
    """Firma z NIP albo osoba prywatna (FA(3): BrakID); tylko nabywcy z Polski."""
    if buyer.country.upper() != "PL":
        raise NotIssuableError(
            f"Nabywca z kraju {buyer.country}: z gry jdg wystawia faktury tylko dla nabywców "
            "z Polski — wystaw ją ręcznie."
        )
    name = buyer.name.strip()
    nip = re.sub(r"[\s-]", "", buyer.nip or "")
    if nip and not validate_nip(nip):
        raise NotIssuableError(f"Nieprawidłowy NIP nabywcy: {buyer.nip}.")
    if buyer.kind == "company" and not nip:
        raise NotIssuableError(
            "Firma bez NIP — uzupełnij NIP nabywcy albo wystaw fakturę na osobę."
        )
    city = f"{buyer.postal_code.strip()} {buyer.city.strip()}".strip()
    address = ", ".join(part for part in (buyer.street.strip(), city) if part)
    if not name or not address:
        raise NotIssuableError("Brak nazwy albo adresu nabywcy (ulica, kod pocztowy, miejscowość).")
    return Buyer(name=name, nip=nip, address=address, email=buyer.email)


def gross_by_key(*invoices: Invoice) -> dict[Key, Decimal]:
    """Brutto pozycji faktur jdg zsumowane per (nazwa, jm, stawka) — np. stan przed korekta."""
    totals: dict[Key, Decimal] = {}
    for invoice in invoices:
        for line in invoice.items:
            key = (line.description, line.unit, int(line.vat_rate))
            totals[key] = totals.get(key, ZERO) + line.gross_value
    return totals


def items_by_key(items: list[GameItem]) -> dict[Key, Decimal]:
    """Brutto pozycji z gry per (nazwa, jm, stawka) — np. stan po korekcie."""
    totals: dict[Key, Decimal] = {}
    for item in items:
        key = (item.name, item.unit, item.rate)
        totals[key] = totals.get(key, ZERO) + pln(item.gross)
    return totals


def difference_lines(before: dict[Key, Decimal], after: dict[Key, Decimal]) -> list[LineItem]:
    """Pozycje roznicowe korekty (po minus przed) dla pozycji, ktorych kwota sie zmienila."""
    lines = []
    for key in [*before, *(k for k in after if k not in before)]:
        diff = after.get(key, ZERO) - before.get(key, ZERO)
        if diff:
            name, unit, rate = key
            lines.append(line_for(name, unit, Decimal("1"), diff, rate))
    return lines
