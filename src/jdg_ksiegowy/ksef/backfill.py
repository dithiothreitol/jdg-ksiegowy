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
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from jdg_ksiegowy.invoice.generator_docx import generate_invoice_docx
from jdg_ksiegowy.invoice.generator_xml import read_verified_xml
from jdg_ksiegowy.invoice.models import Invoice
from jdg_ksiegowy.ksef.client import KSeFClient
from jdg_ksiegowy.ksef.qr import verification_url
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


def apply_match(
    repo: InvoiceRepository, inv: Invoice, match: BackfillMatch, xml: bytes, *, nip: str, env: str
) -> None:
    if match.invoice_number != inv.number or (inv.ksef_env and inv.ksef_env != env):
        raise ValueError("Niezgodny numer faktury lub środowisko KSeF.")
    check_ksef_number(match.ksef_number)
    # Stary dokument pozostaje dostępny do momentu zatwierdzenia zapisu w bazie.
    docx = None
    if inv.docx_path:
        original = Path(inv.docx_path)
        docx = original.with_name(f"{original.stem}_ksef_{uuid4().hex}.docx")
        numbered = inv.model_copy(update={"ksef_number": match.ksef_number})
        url = verification_url(nip, inv.issue_date, xml, env)
        with TemporaryDirectory(dir=original.parent) as temp:
            staged = Path(temp) / "invoice.docx"
            generate_invoice_docx(numbered, staged, qr_url=url)
            staged.replace(docx)
    if read_verified_xml(inv) != xml:
        raise ValueError("Zmieniono XML podczas uzgadniania numeru KSeF.")
    repo.publish_ksef_number(
        inv,
        match.ksef_number,
        match.acquired_at,
        env=env,
        xml_sha256=sha256(xml).hexdigest(),
        docx_path=str(docx) if docx else None,
    )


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

    # Błędny format w dalszej części odpowiedzi nie może przerwać rozpoczętej partii.
    for inv in pending:
        if inv.ksef_env and inv.ksef_env != client.env:
            continue
        candidates = by_number.get(inv.number)
        if candidates and len(candidates) == 1:
            check_ksef_number(candidates[0].ksef_number)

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
        if not meta.ksef_number:
            conflicts[inv.number] = "Brak numeru KSeF w metadanych."
            continue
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
        match = BackfillMatch(inv.number, meta.ksef_number, meta.acquisition_date)
        if apply:
            try:
                apply_match(repo, inv, match, xml, nip=client.nip, env=client.env)
            except (OSError, ValueError) as exc:
                conflicts[inv.number] = str(exc)
                continue
        matched.append(match)
    return BackfillResult(matched=matched, missing=missing, applied=apply, conflicts=conflicts)
