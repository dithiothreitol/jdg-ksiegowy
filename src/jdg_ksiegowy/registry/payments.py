"""Platnosci faktur — import wyciagu CSV z banku i dopasowanie przelewow."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from jdg_ksiegowy.invoice.models import Invoice


@dataclass
class BankRow:
    """Wiersz z wyciagu bankowego (CSV)."""

    transaction_date: date
    amount: Decimal
    description: str
    raw: str = ""
    currency: str = "PLN"
    transaction_id: str = ""

    @property
    def key(self) -> str:
        """Identyfikacja działa też po zmianie nazwy lub zakresu wyciągu."""
        identity = (
            ["bank", self.transaction_id.strip()]
            if self.transaction_id.strip()
            else [
                "row",
                self.transaction_date.isoformat(),
                str(self.amount.normalize()),
                self.currency,
                " ".join(self.description.casefold().split()),
            ]
        )
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


@dataclass
class MatchResult:
    matched: list[tuple[BankRow, Invoice]] = field(default_factory=list)
    unmatched_bank: list[BankRow] = field(default_factory=list)
    unmatched_invoices: list[Invoice] = field(default_factory=list)


def awaiting_payment(invoice: Invoice) -> bool:
    """Naleznosc do zaplaty: niezaplacona i na plus (korekta zmniejszajaca nie jest naleznoscia)."""
    return invoice.paid_at is None and invoice.total_gross > 0


def overdue(invoices: list[Invoice], today: date) -> list[Invoice]:
    """Naleznosci po terminie."""
    return [i for i in invoices if awaiting_payment(i) and i.payment_due < today]


def unpaid(invoices: list[Invoice], today: date) -> list[Invoice]:
    """Naleznosci przed terminem."""
    return [i for i in invoices if awaiting_payment(i) and i.payment_due >= today]


def _amount(raw: str) -> Decimal:
    value = Decimal(raw.strip().replace(" ", "").replace("\xa0", "").replace(",", "."))
    if not value.is_finite():
        raise ValueError("Nieprawidłowa kwota")
    return value


def _bank_fields(row: dict[str, str]) -> dict[str, str]:
    fields = {k.strip().casefold(): (v or "").strip() for k, v in row.items() if k}
    return {
        "currency": fields.get("waluta", fields.get("currency", "PLN")).upper(),
        "transaction_id": next(
            (
                fields[k]
                for k in (
                    "transaction_id",
                    "transaction id",
                    "id operacji",
                    "identyfikator transakcji",
                )
                if fields.get(k)
            ),
            "",
        ),
    }


def _parse_mbank_csv(content: str) -> list[BankRow]:
    """CSV mBanku: #Data operacji;Opis operacji;...;Kwota;Waluta."""
    rows = []
    for row in csv.DictReader(io.StringIO(content), delimiter=";"):
        raw_date = (row.get("#Data operacji") or "").strip()
        if not raw_date:
            continue
        try:
            rows.append(
                BankRow(
                    date.fromisoformat(raw_date),
                    _amount(row.get("Kwota") or "0"),
                    " ".join(filter(None, (row.get("Opis operacji"), row.get("Tytuł")))).strip(),
                    str(row),
                    **_bank_fields(row),
                )
            )
        except (ValueError, InvalidOperation):
            continue  # stopki/podsumowania wyciagu nie sa transakcjami
    return rows


def _parse_generic_csv(content: str) -> list[BankRow]:
    """CSV z naglowkiem: kolumny daty, kwoty i opisu rozpoznawane po nazwie."""
    reader = csv.DictReader(io.StringIO(content))
    fields = reader.fieldnames or []
    date_col = next((f for f in fields if "date" in f.lower() or "data" in f.lower()), None)
    amount_col = next((f for f in fields if "amount" in f.lower() or "kwota" in f.lower()), None)
    desc_cols = [
        f for f in fields if any(tag in f.lower() for tag in ("desc", "opis", "tytuł", "title"))
    ]
    if not date_col or not amount_col:
        return []
    rows = []
    for row in reader:
        try:
            rows.append(
                BankRow(
                    date.fromisoformat((row[date_col] or "").strip()),
                    _amount(row[amount_col] or ""),
                    " ".join((row[f] or "").strip() for f in desc_cols).strip(),
                    str(row),
                    **_bank_fields(row),
                )
            )
        except (ValueError, InvalidOperation):
            continue
    return rows


def parse_bank_csv(path: Path | str) -> list[BankRow]:
    """Rozpoznaj format CSV z banku i zwroc transakcje."""
    content = Path(path).read_text(encoding="utf-8-sig")
    if "#Data operacji" in content[:500]:
        return _parse_mbank_csv(content)
    return _parse_generic_csv(content)


def match_payments(
    bank_rows: list[BankRow], invoices: list[Invoice], *, used: set[str] | None = None
) -> MatchResult:
    """Tylko pełna kwota i jednoznaczne przypisanie w obu kierunkach."""
    used = used or set()
    pending = [inv for inv in invoices if awaiting_payment(inv)]
    by_number: dict[str, list[Invoice]] = defaultdict(list)
    by_amount: dict[Decimal, list[Invoice]] = defaultdict(list)
    for inv in invoices:
        by_number[inv.number.casefold()].append(inv)
        by_amount[inv.total_gross].append(inv)

    imports = [row for row in bank_rows if row.amount.is_finite() and row.amount > 0]
    keys = Counter(row.key for row in imports)
    candidates: dict[int, Invoice] = {}
    for i, row in enumerate(imports):
        if row.currency != "PLN" or row.key in used or keys[row.key] != 1:
            continue
        # Nawet obcy, wielokrotny lub już rozliczony numer wyklucza dopasowanie po kwocie.
        numbers = re.findall(r"(?<![\w/])[\w.-]+(?:/[\w-]+)+(?![\w/])", row.description.casefold())
        if numbers:
            numbered = by_number[numbers[0]] if len(numbers) == 1 else []
            if (
                len(numbered) == 1
                and awaiting_payment(numbered[0])
                and numbered[0].total_gross == row.amount
            ):
                candidates[i] = numbered[0]
            continue
        # Nieznany format numeru albo tytuł częściowej wpłaty wymaga uzgodnienia.
        if re.search(
            r"\d|\b(?:faktura|faktury|fv|invoice|rata|zaliczka)\b|częściow", row.description, re.I
        ):
            continue
        choices = [
            inv
            for inv in by_amount[row.amount]
            if abs((row.transaction_date - inv.payment_due).days) <= 30
        ]
        if len(choices) == 1 and awaiting_payment(choices[0]):
            candidates[i] = choices[0]

    counts = Counter(inv.id for inv in candidates.values())
    result = MatchResult()
    assigned = set()
    for i, row in enumerate(imports):
        candidate = candidates.get(i)
        if candidate is None or counts[candidate.id] != 1:
            result.unmatched_bank.append(row)
        else:
            result.matched.append((row, candidate))
            assigned.add(candidate.id)
    result.unmatched_invoices = [inv for inv in pending if inv.id not in assigned]
    return result
