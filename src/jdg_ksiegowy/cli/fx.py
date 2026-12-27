"""jdg fx ... — różnice kursowe do faktur sprzedaży."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated

import typer

from jdg_ksiegowy.app import fx as app
from jdg_ksiegowy.cli.output import command
from jdg_ksiegowy.cli.params import day, money

fx = typer.Typer(
    help="Różnice kursowe (kursowe różnice kursowe) do faktur sprzedaży.", no_args_is_help=True
)


@command(fx, "add", output=app.FxDifferenceView, prefix="fx")
def add(
    invoice: Annotated[
        str, typer.Option(help="Numer faktury sprzedaży, do której należy różnica.")
    ],
    currency: Annotated[str, typer.Option(help="Waluta obca (ISO 4217, np. EUR).")],
    amount_fx: Annotated[Decimal, typer.Option(parser=money, help="Kwota w walucie obcej.")],
    booking_rate: Annotated[
        Decimal, typer.Option(parser=money, help="Kurs faktury (NBP z dnia przychodu).")
    ],
    payment_date: Annotated[
        date, typer.Option(parser=day, help="Data zapłaty — miesiąc ujęcia różnicy.")
    ],
    settlement_rate: Annotated[
        Decimal | None,
        typer.Option(parser=money, help="Kurs rozliczenia (bank albo NBP z dnia zapłaty)."),
    ] = None,
    received_pln: Annotated[
        Decimal | None,
        typer.Option(parser=money, help="Kwota otrzymana w PLN (zamiast kursu rozliczenia)."),
    ] = None,
    voucher_ref: Annotated[
        str | None, typer.Option(help="Numer dowodu wewnętrznego, np. DW R_KURS/01/11/2026.")
    ] = None,
    dry_run: Annotated[bool, typer.Option(help="Pokaż wyliczenie bez zapisu.")] = False,
) -> app.FxDifferenceView:
    """Dodaj różnicę kursową do faktury (zysk +, strata −)."""
    return app.add_fx_difference(
        app.AddFxDifferenceInput(
            invoice_number=invoice,
            currency=currency,
            amount_fx=amount_fx,
            booking_rate=booking_rate,
            payment_date=payment_date,
            settlement_rate=settlement_rate,
            received_pln=received_pln,
            voucher_ref=voucher_ref,
        ),
        dry_run=dry_run,
    )


@command(fx, "list", output=app.FxDifferenceList, prefix="fx", read_only=True)
def list_(
    year: Annotated[int | None, typer.Option(help="Rok (wg daty zapłaty).")] = None,
    month: Annotated[int | None, typer.Option(min=1, max=12)] = None,
) -> app.FxDifferenceList:
    """Różnice kursowe z podsumowaniem miesięcy (kwoty ze znakiem)."""
    return app.list_fx_differences(year=year, month=month)
