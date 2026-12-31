"""Uzupelnienie numerow KSeF dla faktur wyslanych przed poprawka klienta.

Do wersji 0.2 rejestr zapisywal numer referencyjny wysylki zamiast numeru KSeF,
wiec JPK oznaczal takie faktury jako BFK. Odpytujemy KSeF o faktury, w ktorych
jestesmy sprzedawca, i sprawdzamy numer, sprzedawcę, środowisko oraz skrót XML.
"""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256

from jdg_ksiegowy.invoice.generator_xml import read_verified_xml
from jdg_ksiegowy.ksef.client import KSeFClient
from jdg_ksiegowy.registry.repository import InvoiceRepository
from jdg_ksiegowy.validators import check_ksef_number


@dataclass(frozen=True)
class BackfillMatch:
    invoice_number: str
    ksef_number: str
    acquired_at: datetime | None


@dataclass(frozen=True)
class BackfillResult:
    matched: list[BackfillMatch]
    missing: list[str]  # faktury bez numeru KSeF, ktorych KSeF nie zna
    applied: bool
    conflicts: dict[str, str]


def backfill_ksef_numbers(
    client: KSeFClient,
    repo: InvoiceRepository,
    *,
    today: date,
    apply: bool,
) -> BackfillResult:
    """Znajdz numery KSeF faktur, ktore ich nie maja; zapisz gdy `apply`."""
    pending = [i for i in repo.list() if not i.ksef_number and i.issue_date.year >= 2026]
    if not pending:
        return BackfillResult(matched=[], missing=[], applied=apply, conflicts={})

    date_from = min(i.issue_date for i in pending)
    metadata = client.query_metadata(date_from, today, role="seller", include_corrections=True)
    by_number = defaultdict(list)
    for candidate in metadata:
        by_number[candidate.invoice_number].append(candidate)

    matched: list[BackfillMatch] = []
    missing: list[str] = []
    conflicts: dict[str, str] = {}
    for inv in pending:
        if inv.ksef_env and inv.ksef_env != client.env:
            conflicts[inv.number] = "Inne środowisko KSeF."
            continue
        candidates = by_number.get(inv.number)
        if not candidates:
            missing.append(inv.number)
            continue
        if len(candidates) != 1:
            conflicts[inv.number] = "Wiele faktur KSeF o tym numerze."
            continue
        meta = candidates[0]
        check_ksef_number(meta.ksef_number)
        try:
            xml = read_verified_xml(inv)
        except (ValueError, OSError) as exc:
            conflicts[inv.number] = str(exc)
            continue
        if meta.seller.nip != client.nip or meta.issue_date != inv.issue_date:
            conflicts[inv.number] = "Nie zgadza się sprzedawca lub data wystawienia."
            continue
        if meta.invoice_hash != b64encode(sha256(xml).digest()).decode("ascii"):
            conflicts[inv.number] = "Skrót XML nie zgadza się z KSeF."
            continue
        matched.append(BackfillMatch(inv.number, meta.ksef_number, meta.acquisition_date))

    if apply:
        for m in matched:
            repo.set_ksef_number(m.invoice_number, m.ksef_number, m.acquired_at, env=client.env)
    return BackfillResult(matched=matched, missing=missing, applied=apply, conflicts=conflicts)
