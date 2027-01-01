"""Rozliczenie VAT okresu z przeniesiona nadwyzka (P_39) — z rejestru i zlozonych deklaracji.

Nadwyzka z poprzedniego miesiaca pochodzi z ostatniej przyjetej przez MF deklaracji za ten
okres (pole P_62 z pliku), a gdy jej nie ma — z rozliczenia policzonego z rejestru.
Lancuch zaczyna sie od pierwszego miesiaca z danymi w rejestrze (wczesniej nadwyzka = 0).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from jdg_ksiegowy.app.errors import ConflictError
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.expenses.models import Expense
from jdg_ksiegowy.invoice.models import Invoice
from jdg_ksiegowy.registry.repository import (
    ExpenseRepository,
    Filing,
    FilingRepository,
    InvoiceRepository,
)
from jdg_ksiegowy.tax.filing import latest_declaration
from jdg_ksiegowy.tax.jpk import VatSettlement, period_fields, settle_vat

ZERO = Decimal("0")
Period = tuple[int, int]


def previous(period: Period) -> Period:
    year, month = period
    return (year - 1, 12) if month == 1 else (year, month - 1)


@dataclass
class VatLedger:
    """Dane rejestru potrzebne do rozliczen VAT kolejnych miesiecy."""

    invoices: list[Invoice]
    expenses: list[Expense]
    declared: dict[Period, list[Filing] | Decimal]  # od najnowszej wysyłki lub ustalone P_62

    @classmethod
    def load(cls, *, env: str | None = None) -> VatLedger:
        env = env or settings.mf.env
        history: dict[Period, list[Filing]] = defaultdict(list)
        for f in FilingRepository().list(form="JPK_V7M"):
            if f.env == env and f.status == "accepted" and f.month:
                history[(f.year, f.month)].append(f)
        # MF ma dwa środowiska. Zakupy demo wolno uwzględnić tylko w teście MF.
        source = "demo" if env == "test" and settings.ksef.env == "demo" else env
        return cls(InvoiceRepository().list(), ExpenseRepository().list(env=source), dict(history))

    def _invoices(self, period: Period) -> list[Invoice]:
        return [i for i in self.invoices if (i.sale_date.year, i.sale_date.month) == period]

    def period_expenses(self, period: Period) -> list[Expense]:
        return [e for e in self.expenses if (e.receive_date.year, e.receive_date.month) == period]

    def carry_forward(self, period: Period) -> Decimal:
        """Nadwyzka podatku naliczonego z poprzedniego okresu (P_39)."""
        start = max((key for key in self.declared if key < period), default=None)
        carry = ZERO
        if start is not None:
            source = self.declared[start]
            carry = (
                source
                if isinstance(source, Decimal)
                else Decimal(latest_declaration(source)[1].totals["P_62"])
            )
            if start == previous(period):
                return carry
        sales, costs = self._group_before(period, start)
        # Puste okresy przenoszą nadwyżkę bez zmiany.
        for key in sorted(sales.keys() | costs.keys()):
            fields = period_fields(sales[key], costs[key])
            carry = settle_vat(fields, costs[key], carry).nadwyzka
        return carry

    def _group_before(
        self,
        period: Period,
        start: Period | None = None,
    ) -> tuple[dict[Period, list[Invoice]], dict[Period, list[Expense]]]:
        sales: dict[Period, list[Invoice]] = defaultdict(list)
        costs: dict[Period, list[Expense]] = defaultdict(list)
        for invoice in self.invoices:
            key = (invoice.sale_date.year, invoice.sale_date.month)
            if key < period and (start is None or key > start):
                sales[key].append(invoice)
        for expense in self.expenses:
            key = (expense.receive_date.year, expense.receive_date.month)
            if key < period and (start is None or key > start):
                costs[key].append(expense)
        return sales, costs

    def due_history(self, before: Period) -> dict[Period, Decimal | None]:
        """Kwoty dla przypomnień. Brak dowodu pozostawia okres do uzgodnienia."""
        sales, costs = self._group_before(before)
        periods = sales.keys() | costs.keys() | {key for key in self.declared if key < before}
        due: dict[Period, Decimal | None] = {}
        carry: Decimal | None = ZERO
        for key in sorted(periods):
            source = self.declared.get(key)
            if isinstance(source, list):
                try:
                    totals = latest_declaration(source)[1].totals
                    due[key] = Decimal(totals["P_51"])
                    carry = Decimal(totals["P_62"])
                except (ConflictError, ArithmeticError):
                    due[key] = carry = None
            elif isinstance(source, Decimal):
                due[key] = None
                carry = source
            elif carry is None:
                due[key] = None
            else:
                fields = period_fields(sales[key], costs[key])
                settlement = settle_vat(fields, costs[key], carry)
                due[key], carry = settlement.to_pay, settlement.nadwyzka
        return due

    def settlement(self, period: Period) -> VatSettlement:
        expenses = self.period_expenses(period)
        fields = period_fields(self._invoices(period), expenses)
        return settle_vat(fields, expenses, self.carry_forward(period))
