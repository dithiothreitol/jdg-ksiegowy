"""Stan ksiegowosci na dzien: terminy z kwotami, faktury po terminie, podsumowanie miesiaca.

Czyta rejestr (faktury, koszty, zaplaty, deklaracje) i nie siega do sieci. Kwoty
zobowiazan licza te same funkcje co raporty (`tax.obligations`, `tax.vat_period`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum

from jdg_ksiegowy.config import settings
from jdg_ksiegowy.expenses.models import Expense
from jdg_ksiegowy.invoice.models import Invoice
from jdg_ksiegowy.registry.payments import overdue, unpaid
from jdg_ksiegowy.registry.repository import TaxPayment, TaxPaymentRepository
from jdg_ksiegowy.tax.deadlines import monthly_deadlines
from jdg_ksiegowy.tax.income import income_date
from jdg_ksiegowy.tax.obligations import (
    Contributions,
    monthly_contributions,
    monthly_ryczalt,
    social_mode_on,
)
from jdg_ksiegowy.tax.vat_period import VatLedger, previous
from jdg_ksiegowy.tax.zus import MissingTaxParamsError, missing_components

ZERO = Decimal("0")


class ReminderLevel(StrEnum):
    INFO = "info"  # termin za >7 dni
    WARN = "warn"  # termin za 1-7 dni
    URGENT = "urgent"  # dzis lub jutro
    OVERDUE = "overdue"  # po terminie
    PAID = "paid"  # zaplacone (wg ewidencji zaplat)
    REVIEW = "review"  # wcześniejszy okres bez potwierdzenia zamknięcia


@dataclass(frozen=True)
class Reminder:
    label: str
    due_date: date
    amount: Decimal | None  # None gdy nie da sie policzyc
    level: ReminderLevel
    days_until: int  # ujemne = po terminie
    key: str = ""  # stabilny identyfikator (synchronizacja z kalendarzem)


@dataclass
class DashboardSnapshot:
    today: date
    reminders: list[Reminder] = field(default_factory=list)
    prior_reminders: list[Reminder] = field(default_factory=list)
    unpaid_invoices: list[Invoice] = field(default_factory=list)
    overdue_invoices: list[Invoice] = field(default_factory=list)
    month_sales_net: Decimal = ZERO
    month_sales_vat: Decimal = ZERO
    month_expenses_net: Decimal = ZERO
    month_expenses_vat: Decimal = ZERO
    estimated_ryczalt: Decimal = ZERO
    estimated_zus: Decimal | None = ZERO
    notes: list[str] = field(default_factory=list)


class Dashboard:
    def __init__(self, today: date | None = None):
        self.today = today or date.today()

    def snapshot(self) -> DashboardSnapshot:
        ledger = VatLedger.load()
        invoices, expenses = ledger.invoices, ledger.expenses
        payments = TaxPaymentRepository().list()
        year, month = self.today.year, self.today.month
        prev_year, prev_month = previous((year, month))

        snap = DashboardSnapshot(today=self.today)
        if month in (12, 1):
            check_year = year + 1 if month == 12 else year
            missing = missing_components(check_year)
            if missing:
                snap.notes.append(f"Brak parametrów ZUS na {check_year} ({', '.join(missing)}).")
        snap.unpaid_invoices = unpaid(invoices, self.today)
        snap.overdue_invoices = overdue(invoices, self.today)
        current = [i for i in invoices if (i.sale_date.year, i.sale_date.month) == (year, month)]
        snap.month_sales_net = sum((i.total_net for i in current), ZERO)
        snap.month_sales_vat = sum((i.total_vat for i in current), ZERO)
        snap.month_expenses_net, snap.month_expenses_vat = _deductible(expenses, year, month)

        snap.estimated_ryczalt = monthly_ryczalt(
            invoices, payments, prev_year, prev_month, settings.seller.ryczalt_rate
        ).tax
        try:
            contributions = monthly_contributions(
                invoices,
                payments,
                prev_year,
                prev_month,
                social_mode=social_mode_on(date(prev_year, prev_month, 1)),
                voluntary_sickness=settings.seller.zus_voluntary_sickness,
            )
            snap.estimated_zus = contributions.total
        except MissingTaxParamsError as e:
            contributions = None
            snap.estimated_zus = None
            snap.notes.append(str(e))
        history = ledger.due_history((year, month))
        vat_to_pay = history.get((prev_year, prev_month), ZERO)
        if vat_to_pay is None:
            snap.notes.append("Sprawdź XML przyjętego JPK przed ustaleniem kwoty VAT.")

        snap.reminders = self._tax_reminders(
            prev_year,
            prev_month,
            snap.estimated_ryczalt,
            contributions,
            vat_to_pay,
            payments,
            jpk_accepted=(prev_year, prev_month) in ledger.declared,
        )
        snap.reminders += self._invoice_reminders(snap.overdue_invoices, snap.unpaid_invoices)
        snap.prior_reminders = self._prior_periods(
            ledger, payments, history, (prev_year, prev_month)
        )
        snap.reminders.sort(key=lambda r: r.due_date)
        return snap

    def _prior_periods(
        self,
        ledger: VatLedger,
        payments: list[TaxPayment],
        history: dict[tuple[int, int], Decimal | None],
        before: tuple[int, int],
    ) -> list[Reminder]:
        """Odtwórz stan wcześniejszych okresów z danymi. Bez założenia ciągłości ksiąg."""
        years: dict[int, list[Invoice]] = defaultdict(list)
        periods = set(history)
        for invoice in ledger.invoices:
            earned = income_date(invoice)
            years[earned.year].append(invoice)
            periods.add((earned.year, earned.month))
        periods.update((p.year, p.month) for p in payments)
        out = []
        for year, month in sorted(periods):
            if (year, month) >= before:
                continue
            sales = years[year]
            income = monthly_ryczalt(sales, payments, year, month, settings.seller.ryczalt_rate)
            try:
                zus = monthly_contributions(
                    sales,
                    payments,
                    year,
                    month,
                    social_mode=social_mode_on(date(year, month, 1)),
                    voluntary_sickness=settings.seller.zus_voluntary_sickness,
                )
            except MissingTaxParamsError:
                zus = None
            rows = self._tax_reminders(
                year,
                month,
                income.tax,
                zus,
                history.get((year, month)),
                payments,
                jpk_accepted=(year, month) in ledger.declared,
            )
            for row in rows:
                if row.level == ReminderLevel.PAID:
                    out.append(row)
                elif not (row.key.startswith("ryczalt-") and row.amount == ZERO):
                    out.append(replace(row, level=ReminderLevel.REVIEW))
        return out

    def _tax_reminders(
        self,
        year: int,
        month: int,
        ryczalt: Decimal,
        zus: Contributions | None,
        vat: Decimal | None,
        payments: list[TaxPayment],
        *,
        jpk_accepted: bool,
    ) -> list[Reminder]:
        deadlines = monthly_deadlines(month, year)
        period = f"{year}-{month:02d}"
        name = f"{month:02d}/{year}"
        paid: dict[str, Decimal] = {
            p.type: p.amount
            for p in payments
            if (p.year, p.month) == (year, month) and p.paid_at and p.paid_at.date() <= self.today
        }

        def balance(kind: str, due: Decimal) -> Decimal:
            return max(ZERO, due - paid.get(kind, ZERO))

        income_left = balance("ryczalt", ryczalt)
        zus_left = (
            None
            if zus is None
            else (balance("zus_health", zus.health) + balance("zus_social", zus.social))
        )
        vat_left = balance("vat", vat) if vat is not None else None
        vat_label = "VAT + JPK_V7M"
        if jpk_accepted:
            vat_label = "VAT"
        elif vat_left == ZERO and paid.get("vat", ZERO) > 0:
            vat_label = "JPK_V7M"
        return [
            self._reminder(
                f"ryczalt-{period}",
                f"Ryczałt za {name}",
                deadlines["ryczalt"],
                income_left,
                paid=not income_left and paid.get("ryczalt", ZERO) > 0,
            ),
            self._reminder(
                f"zus-{period}", f"ZUS za {name}", deadlines["zus"], zus_left, paid=zus_left == ZERO
            ),
            self._reminder(
                f"vat_jpk-{period}",
                f"{vat_label} za {name}",
                deadlines["vat_jpk"],
                vat_left,
                paid=jpk_accepted and vat_left == ZERO,
            ),
        ]

    def _invoice_reminders(self, overdue: list[Invoice], unpaid: list[Invoice]) -> list[Reminder]:
        out = [
            self._reminder(
                f"invoice-{inv.number}",
                f"Faktura {inv.number} ({inv.buyer.name}) — PO TERMINIE",
                inv.payment_due,
                inv.total_gross,
            )
            for inv in overdue
        ]
        out += [
            self._reminder(
                f"invoice-{inv.number}",
                f"Faktura {inv.number} ({inv.buyer.name})",
                inv.payment_due,
                inv.total_gross,
            )
            for inv in unpaid
            if (inv.payment_due - self.today).days <= 7
        ]
        return out

    def _reminder(
        self, key: str, label: str, due: date, amount: Decimal | None, *, paid: bool = False
    ) -> Reminder:
        days = (due - self.today).days
        level = ReminderLevel.PAID if paid else self._level_for(days)
        return Reminder(
            label=label, due_date=due, amount=amount, level=level, days_until=days, key=key
        )

    @staticmethod
    def _level_for(days_until: int) -> ReminderLevel:
        if days_until < 0:
            return ReminderLevel.OVERDUE
        if days_until <= 1:
            return ReminderLevel.URGENT
        if days_until <= 7:
            return ReminderLevel.WARN
        return ReminderLevel.INFO


def _deductible(expenses: list[Expense], year: int, month: int) -> tuple[Decimal, Decimal]:
    rows = [e for e in expenses if (e.receive_date.year, e.receive_date.month) == (year, month)]
    return (
        sum((e.deductible_net for e in rows), ZERO),
        sum((e.deductible_vat for e in rows), ZERO),
    )
