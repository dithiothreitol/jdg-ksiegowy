"""Przypadki użycia: różnice kursowe (kursowe różnice kursowe) do faktur sprzedaży."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ValidationError

from jdg_ksiegowy.app.audit import audit
from jdg_ksiegowy.app.errors import InvalidInputError, NotFoundError
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.fx.models import (
    FxDifference,
    amount_from_rates,
    amount_from_received,
    settlement_rate_from_received,
)
from jdg_ksiegowy.registry.repository import FxDifferenceRepository, InvoiceRepository


class FxDifferenceView(BaseModel):
    """Różnica kursowa: kwota PLN ze znakiem (+ zysk, − strata) i ślad kursów."""

    table_columns: ClassVar[tuple[str, ...]] = (
        "payment_date",
        "invoice_number",
        "currency",
        "amount_fx",
        "booking_rate",
        "settlement_rate",
        "amount_pln",
        "ryczalt_rate",
        "voucher_ref",
    )

    id: str
    payment_date: date
    invoice_number: str
    invoice_ksef_number: str | None
    currency: str
    amount_fx: Decimal
    booking_rate: Decimal
    settlement_rate: Decimal
    amount_pln: Decimal
    ryczalt_rate: Decimal
    voucher_ref: str | None

    @classmethod
    def of(cls, d: FxDifference) -> FxDifferenceView:
        return cls(
            id=d.id,
            payment_date=d.payment_date,
            invoice_number=d.invoice_number,
            invoice_ksef_number=d.invoice_ksef_number,
            currency=d.currency,
            amount_fx=d.amount_fx,
            booking_rate=d.booking_rate,
            settlement_rate=d.settlement_rate,
            amount_pln=d.amount_pln,
            ryczalt_rate=d.ryczalt_rate,
            voucher_ref=d.voucher_ref,
        )


class AddFxDifferenceInput(BaseModel):
    """Wejście: kursy (booking_rate + settlement_rate) albo kwota otrzymana w PLN."""

    invoice_number: str
    currency: str
    amount_fx: Decimal
    booking_rate: Decimal
    payment_date: date
    settlement_rate: Decimal | None = None
    received_pln: Decimal | None = None
    voucher_ref: str | None = None


def _validation_message(e: ValidationError) -> str:
    return "; ".join(str(err["msg"]) for err in e.errors())


def add_fx_difference(inp: AddFxDifferenceInput, *, dry_run: bool = False) -> FxDifferenceView:
    """Zapisz różnicę kursową do faktury sprzedaży.

    Dwa tryby wejścia — dokładnie jeden:
    - `settlement_rate`: kurs rozliczenia (bank albo NBP z dnia zapłaty) — kwota z kursów,
    - `received_pln`: kwota faktycznie otrzymana w PLN — kurs rozliczenia i kwota liczone.

    Stawka ryczałtu jest dziedziczona po sprzedaży (jedyna stawka sprzedawcy — kolumna
    ewidencji, w której księgowy ujmuje różnicę).
    """
    if (inp.settlement_rate is None) == (inp.received_pln is None):
        raise InvalidInputError(
            "Podaj kurs rozliczenia albo kwotę otrzymaną w PLN — dokładnie jedno",
            hint="--settlement-rate (kurs banku/NBP) albo --received-pln (kwota z banku).",
        )
    if inp.amount_fx <= 0 or inp.booking_rate <= 0:
        raise InvalidInputError("Kwota w walucie i kurs faktury muszą być dodatnie")
    invoice = InvoiceRepository().get(inp.invoice_number)
    if invoice is None:
        raise NotFoundError(
            f"Faktura {inp.invoice_number!r} nie istnieje w rejestrze",
            hint="Różnica kursowa musi wskazywać fakturę sprzedaży (`jdg invoice list`).",
        )
    if inp.received_pln is not None:
        settlement_rate = settlement_rate_from_received(inp.amount_fx, inp.received_pln)
        amount_pln = amount_from_received(inp.amount_fx, inp.booking_rate, inp.received_pln)
    else:
        assert inp.settlement_rate is not None
        settlement_rate = inp.settlement_rate
        amount_pln = amount_from_rates(inp.amount_fx, inp.booking_rate, inp.settlement_rate)
    try:
        difference = FxDifference(
            invoice_number=invoice.number,
            invoice_ksef_number=invoice.ksef_number,
            currency=inp.currency,
            amount_fx=inp.amount_fx,
            booking_rate=inp.booking_rate,
            settlement_rate=settlement_rate,
            amount_pln=amount_pln,
            payment_date=inp.payment_date,
            ryczalt_rate=settings.seller.ryczalt_rate,
            voucher_ref=inp.voucher_ref,
        )
    except ValidationError as e:
        raise InvalidInputError(_validation_message(e)) from e
    if not dry_run:
        FxDifferenceRepository().save(difference)
        audit(
            "fx.add",
            difference.invoice_number,
            "ok",
            {"amount_pln": str(difference.amount_pln), "currency": difference.currency},
        )
    return FxDifferenceView.of(difference)


class FxMonthTotal(BaseModel):
    """Podsumowanie miesiąca ujęcia różnic (miesiąc wg daty zapłaty)."""

    month: str
    count: int
    amount_pln: Decimal


class FxDifferenceList(BaseModel):
    count: int
    total_pln: Decimal
    months: list[FxMonthTotal]
    differences: list[FxDifferenceView]


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"))


def list_fx_differences(*, year: int | None = None, month: int | None = None) -> FxDifferenceList:
    """Różnice kursowe z podsumowaniem miesięcy (kwoty ze znakiem)."""
    items = FxDifferenceRepository().list(year=year, month=month)
    groups: dict[str, list[FxDifference]] = {}
    for d in items:
        groups.setdefault(f"{d.payment_date:%Y-%m}", []).append(d)
    return FxDifferenceList(
        count=len(items),
        total_pln=_cents(sum((d.amount_pln for d in items), Decimal("0"))),
        months=[
            FxMonthTotal(
                month=key,
                count=len(group),
                amount_pln=_cents(sum((d.amount_pln for d in group), Decimal("0"))),
            )
            for key, group in groups.items()
        ],
        differences=[FxDifferenceView.of(d) for d in items],
    )
