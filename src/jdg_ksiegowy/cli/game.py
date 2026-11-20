"""jdg game ... — faktury ze sprzedazy w grze Powiatowka."""

from __future__ import annotations

import re
from typing import Annotated

import typer

from jdg_ksiegowy.app import game as app
from jdg_ksiegowy.cli.output import command
from jdg_ksiegowy.cli.params import previous_month

game = typer.Typer(
    help="Powiatówka: faktury ze sprzedaży w grze (wystawienie, KSeF, zgłoszenie w grze).",
    no_args_is_help=True,
)


@command(game, "pending", output=app.GamePendingView, prefix="game", read_only=True)
def pending() -> app.GamePendingView:
    """Faktury zatwierdzone w grze: planowane numery jdg i to, czego jdg nie wystawi."""
    return app.pending()


@command(game, "sync", output=app.GameSyncView, prefix="game", confirmable=True)
def sync(
    confirm: Annotated[str | None, typer.Option(help="Token z podsumowania.")] = None,
) -> app.GameSyncView:
    """Wystaw faktury z gry, wyślij do KSeF i zgłoś w grze (wymaga potwierdzenia)."""
    return app.sync(confirm=confirm)


@command(game, "summary", output=app.GameSalesView, prefix="game", read_only=True)
def summary(
    month: Annotated[
        str | None, typer.Option(help="Miesiąc RRRR-MM (domyślnie poprzedni).")
    ] = None,
) -> app.GameSalesView:
    """Sprzedaż w grze bez faktur i zwroty za miesiąc (B2C) — jdg nie księguje ich w JPK."""
    if month is None:
        year, number = previous_month()
        month = f"{year}-{number:02d}"
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise typer.BadParameter("oczekiwano miesiąca RRRR-MM", param_hint="--month")
    return app.sales_summary(month)
