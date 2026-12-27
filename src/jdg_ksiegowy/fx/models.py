"""Różnice kursowe (kursowe różnice kursowe) do faktur sprzedaży — model domenowy.

Podstawa prawna: art. 6 ust. 1c ustawy o ryczałcie stosuje art. 24c ustawy o PIT
*odpowiednio* — dodatnie różnice kursowe zwiększają przychód, a ujemne zmniejszają
przychód roku podatkowego, w którym powstały (ujemne zapisuje się ze znakiem minus
w tej samej kolumnie stawki ryczałtu co sprzedaż). Tylko różnice od sprzedaży
(ryczałt nie zna kosztów).

Kwota różnicy w PLN jest wyliczana z kwoty w walucie i dwóch kursów:
`amount_fx × (settlement_rate − booking_rate)`. Kurs faktury (`booking_rate`) to kurs
NBP z ostatniego dnia roboczego przed datą przychodu, kurs rozliczenia
(`settlement_rate`) — kurs banku albo NBP z ostatniego dnia roboczego przed zapłatą.
Różnica należy do miesiąca, w którym zapłata wpłynęła (`payment_date`).
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

CENT = Decimal("0.01")
# Kurs rozliczenia liczony z kwoty otrzymanej: 10 miejsc po przecinku, żeby błąd
# zaokrąglenia nie podnosił się przez kwotę walutową do grosza różnicy.
RATE_QUANT = Decimal("0.0000000001")
# Dopuszczalne odchylenie kwoty PLN od iloczynu kwoty i kursów — zaokrąglenie do grosza.
TOLERANCE = CENT

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def amount_from_rates(
    amount_fx: Decimal, booking_rate: Decimal, settlement_rate: Decimal
) -> Decimal:
    """Różnica PLN z kursów: `amount_fx × (kurs rozliczenia − kurs faktury)`, do grosza."""
    return (amount_fx * (settlement_rate - booking_rate)).quantize(CENT, rounding=ROUND_HALF_UP)


def amount_from_received(
    amount_fx: Decimal, booking_rate: Decimal, received_pln: Decimal
) -> Decimal:
    """Różnica PLN z kwoty otrzymanej: `otrzymane PLN − amount_fx × kurs faktury`."""
    booked = (amount_fx * booking_rate).quantize(CENT, rounding=ROUND_HALF_UP)
    return (received_pln - booked).quantize(CENT, rounding=ROUND_HALF_UP)


def settlement_rate_from_received(amount_fx: Decimal, received_pln: Decimal) -> Decimal:
    """Kurs rozliczenia z kwoty otrzymanej: `otrzymane PLN / amount_fx` (10 miejsc)."""
    return (received_pln / amount_fx).quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


class FxDifference(BaseModel):
    """Różnica kursowa do faktury sprzedaży; `amount_pln` ze znakiem: + zysk, − strata."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    invoice_number: str  # faktura sprzedaży, do której należy różnica
    invoice_ksef_number: str | None = None  # numer KSeF faktury — migawka na dzień wpisu
    currency: str
    amount_fx: Decimal  # kwota w walucie, której dotyczy rozliczenie
    booking_rate: Decimal  # kurs faktury (NBP z dnia przychodu)
    settlement_rate: Decimal  # kurs rozliczenia (bank albo NBP z dnia zapłaty)
    amount_pln: Decimal  # różnica w PLN, ze znakiem: dodatnia = zysk, ujemna = strata
    payment_date: date  # data zapłaty — miesiąc ujęcia różnicy
    ryczalt_rate: Decimal  # stawka ryczałtu sprzedaży (kolumna ewidencji)
    voucher_ref: str | None = None  # numer dowodu wewnętrznego, np. "DW R_KURS/01/11/2026"
    created_at: datetime = Field(default_factory=datetime.now)

    @field_validator("currency")
    @classmethod
    def _foreign_currency(cls, v: str) -> str:
        code = v.strip().upper()
        if not _CURRENCY_RE.fullmatch(code) or code == "PLN":
            raise ValueError(
                f"Waluta musi być trzyliterowym kodem obcym (np. EUR, USD), otrzymano {v!r}"
            )
        return code

    @field_validator("amount_fx", "booking_rate", "settlement_rate", "ryczalt_rate")
    @classmethod
    def _positive(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError(f"Wartość musi być dodatnia, otrzymano {v}")
        return v

    @field_validator("amount_pln")
    @classmethod
    def _grosze(cls, v: Decimal) -> Decimal:
        if v != v.quantize(CENT):
            raise ValueError(f"Kwota różnicy musi być w groszach, otrzymano {v}")
        return v

    @model_validator(mode="after")
    def _amount_matches_rates(self) -> FxDifference:
        """Kwota musi wynikać z kursów (z dokładnością do grosza), gdy oba są dane."""
        expected = self.amount_fx * (self.settlement_rate - self.booking_rate)
        if abs(self.amount_pln - expected) > TOLERANCE:
            raise ValueError(
                f"Kwota różnicy {self.amount_pln} PLN niezgodna z kursami: "
                f"{self.amount_fx} × ({self.settlement_rate} − {self.booking_rate}) "
                f"= {expected.quantize(CENT, rounding=ROUND_HALF_UP)} PLN"
            )
        return self
