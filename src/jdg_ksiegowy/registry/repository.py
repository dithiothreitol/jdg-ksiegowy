"""Repozytoria: jedyne miejsce mapowania rekordow ORM <-> modele domenowe.

Reszta kodu (JPK, PIT-28, dashboard, CLI) operuje na `Invoice` / `Expense` /
`Contract` i nie zna SQLAlchemy.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from unicodedata import normalize

from sqlalchemy import Select, or_, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from jdg_ksiegowy.app.errors import ConflictError, InvalidInputError
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.expenses.models import Expense, ExpenseCategory
from jdg_ksiegowy.invoice.models import (
    Buyer,
    Contract,
    Invoice,
    InvoiceKind,
    InvoiceStatus,
    LineItem,
)
from jdg_ksiegowy.registry.db import (
    BankMatchRecord,
    BuyerRecord,
    ContractRecord,
    ExpenseRecord,
    FilingRecord,
    InvoiceItemRecord,
    InvoiceRecord,
    TaxPaymentRecord,
    get_session,
    init_db,
)
from jdg_ksiegowy.registry.payments import BankRow, MatchResult, match_payments
from jdg_ksiegowy.tax.income import income_date
from jdg_ksiegowy.validators import check_ksef_number

SessionFactory = Callable[[], Session]
PeriodBy = Literal["sale_date", "issue_date", "income"]


def _month_range(year: int, month: int) -> tuple[date, date]:
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return date(year, month, 1), end


def _in_period(d: date, year: int, month: int | None) -> bool:
    return d.year == year and (month is None or d.month == month)


class InvoiceNotFoundError(LookupError):
    """Faktury o podanym numerze nie ma w rejestrze."""


class SubmissionConflictError(Exception):
    """Inny proces zajął dokument lub uzgodnił wynik wysyłki."""


def _lock_writes(s: Session) -> None:
    """W SQLite serializuj sprawdzenie i zapis. Transakcja nie obejmuje sieci."""
    s.execute(text("BEGIN IMMEDIATE"))


# --- Faktury sprzedazy ---------------------------------------------------------


def _invoice_to_domain(r: InvoiceRecord) -> Invoice:
    return Invoice(
        id=r.id,
        number=r.number,
        kind=InvoiceKind(r.kind),
        issue_date=r.issue_date,
        sale_date=r.sale_date,
        period_from=r.period_from,
        period_to=r.period_to,
        payment_due=r.payment_due,
        buyer=Buyer(
            name=r.buyer_name,
            nip=r.buyer_nip,
            address=r.buyer_address or "",
            email=r.buyer_email,
            country_code=r.buyer_country,
            eu_vat_number=r.buyer_eu_vat,
        ),
        items=[
            LineItem(
                description=i.description,
                quantity=i.quantity,
                unit=i.unit,
                unit_price_net=i.unit_price_net,
                vat_rate=i.vat_rate,
                vat_code=i.vat_code,
                gtu=i.gtu,
            )
            for i in r.items
        ],
        status=InvoiceStatus(r.status or InvoiceStatus.GENERATED),
        ksef_number=r.ksef_number,
        ksef_reference=r.ksef_reference,
        ksef_sent_at=r.ksef_sent_at,
        ksef_acquired_at=r.ksef_acquired_at,
        paid_at=r.paid_at,
        payment_method="card" if r.payment_method == "card" else "bank_transfer",
        docx_path=r.docx_path,
        xml_path=r.xml_path,
        xml_sha256=r.xml_sha256,
        source_sha256=r.source_sha256,
        ksef_env=r.ksef_env,
        ksef_attempt_id=r.ksef_attempt_id,
        notes=r.notes,
        external_id=r.external_id,
        corrected_number=r.corrected_number,
        corrected_ksef_number=r.corrected_ksef_number,
        corrected_issue_date=r.corrected_issue_date,
        correction_reason=r.correction_reason,
    )


def _apply_invoice(r: InvoiceRecord, inv: Invoice) -> None:
    r.number = inv.number
    r.kind = inv.kind.value
    r.issue_date = inv.issue_date
    r.sale_date = inv.sale_date
    r.period_from = inv.period_from
    r.period_to = inv.period_to
    r.payment_due = inv.payment_due
    r.buyer_name = inv.buyer.name
    r.buyer_nip = inv.buyer.nip
    r.buyer_address = inv.buyer.address
    r.buyer_email = inv.buyer.email
    r.buyer_country = inv.buyer.country_code
    r.buyer_eu_vat = inv.buyer.eu_vat_number
    r.total_net = inv.total_net
    r.total_vat = inv.total_vat
    r.total_gross = inv.total_gross
    r.status = inv.status.value
    r.ksef_number = inv.ksef_number
    r.ksef_reference = inv.ksef_reference
    r.ksef_sent_at = inv.ksef_sent_at
    r.ksef_acquired_at = inv.ksef_acquired_at
    r.paid_at = inv.paid_at
    r.payment_method = inv.payment_method
    r.docx_path = inv.docx_path
    r.xml_path = inv.xml_path
    r.xml_sha256 = inv.xml_sha256
    r.source_sha256 = inv.source_sha256
    r.ksef_env = inv.ksef_env
    r.notes = inv.notes
    r.external_id = inv.external_id
    r.corrected_number = inv.corrected_number
    r.corrected_ksef_number = inv.corrected_ksef_number
    r.corrected_issue_date = inv.corrected_issue_date
    r.correction_reason = inv.correction_reason
    r.items = [
        InvoiceItemRecord(
            position=pos,
            description=item.description,
            quantity=item.quantity,
            unit=item.unit,
            unit_price_net=item.unit_price_net,
            vat_rate=item.vat_rate,
            vat_code=item.vat_code,
            gtu=item.gtu,
            net=item.net_value,
            vat=item.vat_amount,
            gross=item.gross_value,
        )
        for pos, item in enumerate(inv.items, start=1)
    ]


class InvoiceRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def insert_new(self, invoice: Invoice, documents: Callable[[Invoice], Invoice]) -> Invoice:
        """Zajmij numer i external_id przed utworzeniem plików. Błąd cofa wpis."""
        with self._session() as s, s.begin():
            record = InvoiceRecord(id=invoice.id)
            _apply_invoice(record, invoice)
            s.add(record)
            s.flush()
            if invoice.buyer.nip:
                _touch_buyer(s, invoice.buyer, default_vat_rate=_first_rate(invoice))
            stored = documents(invoice)
            record.docx_path = stored.docx_path
            record.xml_path = stored.xml_path
            record.xml_sha256 = stored.xml_sha256
        return stored

    def save(self, invoice: Invoice) -> None:
        """Zapisz (wstaw albo nadpisz) fakture z pozycjami i zapamietaj kontrahenta."""
        with self._session() as s:
            record = s.get(InvoiceRecord, invoice.id) or InvoiceRecord(id=invoice.id)
            _apply_invoice(record, invoice)
            s.add(record)
            if invoice.buyer.nip:
                _touch_buyer(s, invoice.buyer, default_vat_rate=_first_rate(invoice))
            s.commit()

    def get(self, number: str) -> Invoice | None:
        with self._session() as s:
            r = s.scalar(select(InvoiceRecord).where(InvoiceRecord.number == number))
            return _invoice_to_domain(r) if r else None

    def find_external(self, external_id: str) -> Invoice | None:
        """Faktura wystawiona z systemu zewnetrznego (np. z gry) — po jej identyfikatorze."""
        with self._session() as s:
            r = s.scalar(select(InvoiceRecord).where(InvoiceRecord.external_id == external_id))
            return _invoice_to_domain(r) if r else None

    def corrections_of(self, number: str) -> list[Invoice]:
        """Korekty wystawione do faktury `number`, od najstarszej."""
        with self._session() as s:
            rows = s.scalars(
                select(InvoiceRecord)
                .where(InvoiceRecord.corrected_number == number)
                .order_by(InvoiceRecord.issue_date, InvoiceRecord.created_at)
            )
            return [_invoice_to_domain(r) for r in rows]

    def list(
        self,
        *,
        year: int | None = None,
        month: int | None = None,
        by: PeriodBy = "sale_date",
    ) -> list[Invoice]:
        """Faktury z okresu wg wybranej daty, najnowsze pierwsze.

        - `sale_date`: moment obowiazku VAT (art. 19a) — okres JPK_V7M,
        - `issue_date`: data wystawienia,
        - `income`: data uzyskania przychodu (art. 14 ust. 1c) — PIT-28, JPK_EWP.
        """
        with self._session() as s:
            q = select(InvoiceRecord)
            if year is not None and by != "income":
                column = InvoiceRecord.sale_date if by == "sale_date" else InvoiceRecord.issue_date
                start, end = (
                    _month_range(year, month) if month else (date(year, 1, 1), date(year + 1, 1, 1))
                )
                q = q.where(column >= start, column < end)
            invoices = [_invoice_to_domain(r) for r in s.scalars(q)]
        if year is not None and by == "income":
            invoices = [i for i in invoices if _in_period(income_date(i), year, month)]
        key = {
            "sale_date": lambda i: i.sale_date,
            "issue_date": lambda i: i.issue_date,
            "income": income_date,
        }[by]
        return sorted(invoices, key=key, reverse=True)

    def previous_for_buyer(self, invoice: Invoice) -> Invoice | None:
        """Ostatnia wczesniejsza faktura VAT tego samego nabywcy (po NIP, bez NIP po nazwie)."""
        buyer = (
            InvoiceRecord.buyer_nip == invoice.buyer.nip
            if invoice.buyer.nip
            else InvoiceRecord.buyer_name == invoice.buyer.name
        )
        with self._session() as s:
            r = s.scalars(
                select(InvoiceRecord)
                .where(
                    buyer,
                    InvoiceRecord.kind == InvoiceKind.VAT.value,
                    InvoiceRecord.number != invoice.number,
                    InvoiceRecord.issue_date <= invoice.issue_date,
                )
                .order_by(InvoiceRecord.issue_date.desc(), InvoiceRecord.created_at.desc())
                .limit(1)
            ).first()
            return _invoice_to_domain(r) if r else None

    def next_number(self, month: int, year: int, prefix: str = "A", *, skip: int = 0) -> str:
        """Kolejny numer w serii: {prefix}{n}/MM/RRRR.

        `skip` — numer o tyle dalszy: planowanie partii faktur, ktorych rejestr jeszcze nie zna.
        """
        with self._session() as s:
            taken = s.scalars(
                select(InvoiceRecord.number).where(
                    InvoiceRecord.number.like(f"{prefix}%/{month:02d}/{year}")
                )
            ).all()
        heads = (n[len(prefix) :].split("/")[0] for n in taken)
        seqs = [int(h) for h in heads if h.isdigit()]
        return f"{prefix}{max(seqs, default=0) + 1 + skip}/{month:02d}/{year}"

    def claim_ksef(self, number: str, invoice_id: str, env: str, digest: str) -> str:
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, number)
            if (
                r.id != invoice_id
                or r.ksef_attempt_id
                or r.ksef_number
                or r.ksef_reference
                or (r.xml_sha256 and r.xml_sha256 != digest)
            ):
                raise SubmissionConflictError(f"Nie można ponownie wysłać faktury {number}.")
            attempt = str(uuid.uuid4())
            r.ksef_attempt_id = attempt
            r.ksef_env = env
            r.xml_sha256 = digest
            s.commit()
            return attempt

    def record_ksef_reference(self, number: str, attempt: str, reference: str) -> None:
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, number)
            if r.ksef_attempt_id != attempt or r.ksef_number:
                raise SubmissionConflictError(f"Zmieniono stan wysyłki {number}.")
            r.ksef_reference = reference
            s.commit()

    def release_ksef(self, number: str, attempt: str) -> None:
        """Tylko po potwierdzonym odrzuceniu lub błędzie przed nadaniem."""
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, number)
            if r.ksef_attempt_id != attempt or r.ksef_number:
                raise SubmissionConflictError(f"Zmieniono stan wysyłki {number}.")
            r.ksef_attempt_id = r.ksef_reference = r.ksef_env = None
            s.commit()

    def mark_sent_ksef(
        self,
        number: str,
        *,
        reference: str,
        ksef_number: str | None,
        acquired_at: datetime | None = None,
        upo_path: str | None = None,
        sent_at: datetime | None = None,
        env: str | None = None,
        xml_sha256: str | None = None,
        attempt: str | None = None,
    ) -> None:
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, number)
            if r.ksef_attempt_id != attempt or r.ksef_number:
                raise SubmissionConflictError(f"Zmieniono stan wysyłki {number}.")
            if ksef_number:
                r.ksef_attempt_id = None
            r.status = InvoiceStatus.SENT_KSEF.value if r.paid_at is None else r.status
            r.ksef_reference = reference
            r.ksef_env = env
            r.xml_sha256 = xml_sha256 or r.xml_sha256
            r.ksef_number = ksef_number
            r.ksef_acquired_at = acquired_at
            r.ksef_upo_path = upo_path
            r.ksef_sent_at = sent_at or datetime.now()
            s.commit()

    def save_ksef_upo_path(self, number: str, path: str) -> None:
        with self._session() as s:
            self._require(s, number).ksef_upo_path = path
            s.commit()

    def set_ksef_number(
        self, number: str, ksef_number: str, acquired_at: datetime | None, *, env: str | None = None
    ) -> None:
        """Uzupełnij potwierdzony numer dla wcześniej zarejestrowanej wysyłki."""
        from jdg_ksiegowy.invoice.generator_xml import read_verified_xml
        from jdg_ksiegowy.ksef.backfill import BackfillMatch, apply_match

        inv = self.get(number)
        if (
            inv is None
            or inv.ksef_number
            or not inv.xml_sha256
            or not (inv.ksef_attempt_id or inv.ksef_reference)
        ):
            raise ValueError(f"Brak oczekującej wysyłki z zapisanym skrótem XML dla {number}.")
        if not inv.ksef_env or inv.ksef_env != settings.ksef.env or (env and env != inv.ksef_env):
            raise ValueError(f"Niezgodne środowisko KSeF faktury {number}.")
        apply_match(
            self,
            inv,
            BackfillMatch(number, ksef_number, acquired_at),
            read_verified_xml(inv),
            nip=settings.seller.nip,
            env=inv.ksef_env,
        )

    def publish_ksef_number(
        self,
        expected: Invoice,
        ksef_number: str,
        acquired_at: datetime | None,
        *,
        env: str,
        xml_sha256: str,
        docx_path: str | None,
    ) -> None:
        """Opublikuj numer i ścieżkę nowego DOCX razem, tylko dla sprawdzonej wersji."""
        check_ksef_number(ksef_number)
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, expected.number)
            if (
                r.ksef_number
                or (r.ksef_env and env != r.ksef_env)
                or _invoice_to_domain(r) != expected
            ):
                raise ValueError(f"Zmieniono stan faktury {expected.number}. Ponów uzgodnienie.")
            r.ksef_env = env
            r.ksef_attempt_id = None
            r.ksef_number = ksef_number
            r.ksef_acquired_at = acquired_at
            r.xml_sha256 = xml_sha256
            r.docx_path = docx_path
            if r.paid_at is None:
                r.status = InvoiceStatus.SENT_KSEF.value
            s.commit()

    def mark_paid(self, number: str, paid_at: datetime) -> None:
        with self._session() as s:
            _lock_writes(s)
            r = self._require(s, number)
            if r.paid_at is not None:
                raise ValueError(f"Faktura {number!r} jest już zapłacona ({r.paid_at:%Y-%m-%d})")
            r.paid_at = paid_at
            r.status = InvoiceStatus.PAID.value
            s.commit()

    def reconcile(self, rows: Sequence[BankRow], *, auto_mark: bool) -> MatchResult:
        """Trwały klucz przelewu i status faktury zapisują się w tej samej transakcji."""
        with self._session() as s:
            if auto_mark:
                _lock_writes(s)
            records = {r.id: r for r in s.scalars(select(InvoiceRecord))}
            used = set(s.scalars(select(BankMatchRecord.transaction_key)))
            invoices = [_invoice_to_domain(r) for r in records.values()]
            result = match_payments(list(rows), invoices, used=used)
            if auto_mark:
                for row, inv in result.matched:
                    record = records[inv.id]
                    record.paid_at = datetime.combine(row.transaction_date, datetime.min.time())
                    record.status = InvoiceStatus.PAID.value
                    s.add(
                        BankMatchRecord(
                            transaction_key=row.key,
                            invoice_id=inv.id,
                            transaction_date=row.transaction_date,
                            amount=row.amount,
                        )
                    )
                s.commit()
            return result

    @staticmethod
    def _require(s: Session, number: str) -> InvoiceRecord:
        r = s.scalar(select(InvoiceRecord).where(InvoiceRecord.number == number))
        if r is None:
            raise InvoiceNotFoundError(f"Faktura {number!r} nie istnieje w rejestrze")
        return r


def _first_rate(inv: Invoice) -> Decimal | None:
    return inv.items[0].vat_rate if inv.items else None


# --- Kontrahenci ---------------------------------------------------------------


@dataclass(frozen=True)
class KnownBuyer:
    """Kontrahent z rejestru — dane do podpowiedzi przy kolejnej fakturze."""

    buyer: Buyer
    default_description: str | None


def _touch_buyer(s: Session, buyer: Buyer, default_vat_rate: Decimal | None) -> None:
    existing = s.scalar(select(BuyerRecord).where(BuyerRecord.nip == buyer.nip))
    now = datetime.now()
    if existing is None:
        s.add(
            BuyerRecord(
                id=str(uuid.uuid4()),
                name=buyer.name,
                nip=buyer.nip,
                eu_vat_number=buyer.eu_vat_number,
                address=buyer.address,
                email=buyer.email,
                country_code=buyer.country_code,
                default_vat_rate=default_vat_rate,
                created_at=now,
                last_used_at=now,
            )
        )
        return
    existing.name = buyer.name
    existing.address = buyer.address or existing.address
    existing.email = buyer.email or existing.email
    existing.last_used_at = now


class BuyerRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def find_by_nip(self, nip: str) -> KnownBuyer | None:
        if not nip:
            return None
        with self._session() as s:
            r = s.scalar(select(BuyerRecord).where(BuyerRecord.nip == nip))
            return self._to_known(r) if r else None

    def find_by_name(self, name: str) -> KnownBuyer | None:
        if not name:
            return None
        with self._session() as s:
            r = s.scalar(
                select(BuyerRecord)
                .where(BuyerRecord.name.ilike(f"%{name}%"))
                .order_by(BuyerRecord.last_used_at.desc())
            )
            return self._to_known(r) if r else None

    def remember_description(self, nip: str, description: str) -> None:
        """Zapamietaj opis uslugi jako domyslny, jesli kontrahent go jeszcze nie ma."""
        with self._session() as s:
            r = s.scalar(select(BuyerRecord).where(BuyerRecord.nip == nip))
            if r is not None and not r.default_description:
                r.default_description = description
                s.commit()

    @staticmethod
    def _to_known(r: BuyerRecord) -> KnownBuyer:
        return KnownBuyer(
            buyer=Buyer(
                name=r.name,
                nip=r.nip or "",
                address=r.address or "",
                email=r.email,
                country_code=r.country_code or "PL",
                eu_vat_number=r.eu_vat_number,
            ),
            default_description=r.default_description,
        )


# --- Koszty --------------------------------------------------------------------


def _expense_to_domain(r: ExpenseRecord) -> Expense:
    return Expense(
        id=r.id,
        seller_name=r.seller_name,
        seller_nip=r.seller_nip,
        seller_country=r.seller_country or "PL",
        document_number=r.document_number,
        issue_date=r.issue_date,
        receive_date=r.receive_date,
        description=r.description or "",
        category=ExpenseCategory(r.category) if r.category else ExpenseCategory.INNE,
        total_net=r.total_net,
        total_vat=r.total_vat,
        vat_rate=r.vat_rate if r.vat_rate is not None else Decimal("23"),
        vat_deduction_pct=r.vat_deduction_pct,
        reverse_charge=r.reverse_charge,
        file_path=r.file_path,
        notes=r.notes,
        ksef_number=r.ksef_number,
        ksef_env=r.ksef_env,
    )


class ExpenseConflictError(ConflictError):
    """Próba zmiany istniejącego kosztu podczas dodawania dokumentu."""


class ExpenseRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def save(self, expense: Expense) -> bool:
        """Dodaj koszt. Identyczne ponowienie pozostawia istniejący wpis bez zmian."""
        with self._session() as s:
            old = s.get(ExpenseRecord, expense.id)
            if old is not None:
                if _expense_to_domain(old) == expense:
                    return False
                raise ExpenseConflictError(f"Koszt {expense.id} już istnieje z innymi danymi.")
        self.create_many([expense])
        return True

    def create_many(self, expenses: list[Expense]) -> None:
        """Jedna transakcja dla całego importu. Kolizja klucza wycofuje wszystkie wpisy."""
        with self._session() as s:
            _lock_writes(s)
            # Ręczny koszt jest wspólny dla obu kontekstów. Nie może zdublować importu.
            keys = {
                (nip, number, source)
                for nip, number, source in s.execute(
                    select(
                        ExpenseRecord.seller_nip,
                        ExpenseRecord.document_number,
                        ExpenseRecord.ksef_env,
                    ).where(ExpenseRecord.seller_nip.in_({e.seller_nip for e in expenses}))
                )
            }
            imported = {(nip, number) for nip, number, env in keys if env is not None}
            for expense in expenses:
                env = expense.ksef_env
                if expense.ksef_number:
                    if env not in ("prod", "demo", "test"):
                        raise ExpenseConflictError("Wymagane środowisko źródłowe zakupu KSeF.")
                elif env is not None:
                    raise ExpenseConflictError("Brak numeru KSeF dla wskazanego środowiska.")
                key = (expense.seller_nip, expense.document_number)
                if (env is None and key in imported) or (
                    env is not None and ((*key, None) in keys or (*key, env) in keys)
                ):
                    raise ExpenseConflictError(f"Kolizja z istniejącym kosztem {expense.id}.")
                keys.add((*key, env))
                if env is not None:
                    imported.add(key)
                r = ExpenseRecord(id=expense.id)
                r.seller_name = expense.seller_name
                r.seller_nip = expense.seller_nip
                r.seller_country = expense.seller_country
                r.document_number = expense.document_number
                r.issue_date = expense.issue_date
                r.receive_date = expense.receive_date
                r.description = expense.description
                r.category = expense.category.value
                r.total_net = expense.total_net
                r.total_vat = expense.total_vat
                r.total_gross = expense.total_gross
                r.vat_rate = expense.vat_rate
                r.vat_deduction_pct = expense.vat_deduction_pct
                r.reverse_charge = expense.reverse_charge
                r.file_path = expense.file_path
                r.notes = expense.notes
                r.ksef_number = expense.ksef_number
                r.ksef_env = env
                s.add(r)
            try:
                s.commit()
            except IntegrityError as exc:
                raise ExpenseConflictError(
                    "Konflikt przy zapisie kosztów. Sprawdź rejestr."
                ) from exc

    def list(
        self, *, year: int | None = None, month: int | None = None, env: str | None = None
    ) -> list[Expense]:
        """Koszty wg miesiaca WPLYWU (receive_date) — on decyduje o okresie odliczenia."""
        env = settings.ksef.env if env is None else env
        if env not in ("test", "demo", "prod"):
            raise ExpenseConflictError("Nieznane środowisko KSeF.")
        with self._session() as s:
            q = select(ExpenseRecord).where(
                or_(
                    ExpenseRecord.ksef_env.is_(None),
                    ExpenseRecord.ksef_env == env,
                    ExpenseRecord.ksef_env.not_in(("test", "demo", "prod")),
                )
            )
            if year is not None:
                start, end = (
                    _month_range(year, month) if month else (date(year, 1, 1), date(year + 1, 1, 1))
                )
                q = q.where(ExpenseRecord.receive_date >= start, ExpenseRecord.receive_date < end)
            q = q.order_by(ExpenseRecord.receive_date.desc())
            items = []
            for record in s.scalars(q):
                if record.ksef_number and record.ksef_env != env:
                    raise ExpenseConflictError(
                        f"Nieustalone środowisko zakupu KSeF {record.id}.",
                        hint="Sprawdź źródło przez python -m jdg_ksiegowy.registry.review BAZA.",
                    )
                items.append(_expense_to_domain(record))
            return items

    def known_keys(self) -> tuple[set[str], set[str]]:
        """(id, numery KSeF) juz zapisanych kosztow — do deduplikacji importu."""
        with self._session() as s:
            rows = s.execute(
                select(
                    ExpenseRecord.seller_nip,
                    ExpenseRecord.document_number,
                    ExpenseRecord.ksef_number,
                )
            ).all()
        return (
            {f"{r.seller_nip}-{r.document_number}" for r in rows},
            {r.ksef_number for r in rows if r.ksef_number},
        )


# --- Kontrakty cykliczne -------------------------------------------------------


class ContractRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def save(self, contract: Contract) -> None:
        with self._session() as s:
            r = s.get(ContractRecord, contract.id) or ContractRecord(id=contract.id)
            r.buyer_name = contract.buyer.name
            r.buyer_nip = contract.buyer.nip
            r.buyer_address = contract.buyer.address
            r.buyer_email = contract.buyer.email
            r.description = contract.description
            r.net_amount = contract.net_amount
            r.vat_rate = contract.vat_rate
            r.cycle = contract.cycle
            r.day_of_month = contract.day_of_month
            r.auto_send_ksef = contract.auto_send_ksef
            r.auto_send_email = contract.auto_send_email
            r.active = contract.active
            r.created_at = contract.created_at
            s.add(r)
            s.commit()

    def active(self) -> list[Contract]:
        with self._session() as s:
            rows = s.scalars(select(ContractRecord).where(ContractRecord.active.is_(True)))
            return [
                Contract(
                    id=r.id,
                    buyer=Buyer(
                        name=r.buyer_name,
                        nip=r.buyer_nip,
                        address=r.buyer_address or "",
                        email=r.buyer_email,
                    ),
                    description=r.description,
                    net_amount=r.net_amount,
                    vat_rate=r.vat_rate if r.vat_rate is not None else Decimal("23"),
                    cycle=r.cycle or "monthly",
                    day_of_month=r.day_of_month if r.day_of_month is not None else -1,
                    auto_send_ksef=bool(r.auto_send_ksef),
                    auto_send_email=bool(r.auto_send_email),
                    active=True,
                    created_at=r.created_at or datetime.now(),
                )
                for r in rows
            ]


# --- Zlozone deklaracje (filings) ---------------------------------------------


@dataclass(frozen=True)
class Filing:
    id: int
    form: str
    year: int
    month: int | None
    purpose: int
    file_path: str
    sha256: str
    env: str
    status: str
    reference_number: str | None
    status_code: int | None
    upo_path: str | None
    error: str | None
    created_at: datetime
    submitted_at: datetime | None
    updated_at: datetime | None
    shared_reference: bool = False
    request_id: str | None = None


def _filing(r: FilingRecord, shared_reference: bool = False) -> Filing:
    return Filing(
        id=r.id,
        form=r.form,
        year=r.year,
        month=r.month,
        purpose=r.purpose,
        file_path=r.file_path,
        sha256=r.sha256,
        env=r.env,
        status=r.status,
        reference_number=r.reference_number,
        status_code=r.status_code,
        upo_path=r.upo_path,
        error=r.error,
        created_at=r.created_at,
        submitted_at=r.submitted_at,
        updated_at=r.updated_at,
        shared_reference=shared_reference,
        request_id=r.request_id,
    )


def filing_xml(filing: Filing) -> bytes:
    """Odczytaj i sprawdź dokładnie te bajty, które zapisano przy wysyłce."""
    try:
        data = Path(filing.file_path).read_bytes()
    except OSError as exc:
        raise ConflictError(
            f"Brak dostępu do pliku deklaracji {filing.id} ({filing.env}).",
            hint="Odtwórz plik deklaracji z kopii zapasowej.",
        ) from exc
    if sha256(data).hexdigest() != filing.sha256:
        raise ConflictError(
            f"Plik deklaracji {filing.id} ({filing.env}) ma niezgodny skrót SHA-256.",
            hint="Odtwórz oryginalny XML. Nie zmieniaj skrótu w rejestrze.",
        )
    return data


def _filing_history(s: Session, query: Select[FilingRecord]) -> list[Filing]:
    # Sprawdź również referencje z innych formularzy i okresów poza filtrem użytkownika.
    other = aliased(FilingRecord)
    shared = (
        select(other.id)
        .where(
            other.env == FilingRecord.env,
            other.reference_number == FilingRecord.reference_number,
            other.id != FilingRecord.id,
        )
        .exists()
    )
    rows = s.execute(query.add_columns(shared).order_by(FilingRecord.id.desc()))
    return [_filing(row, conflict) for row, conflict in rows]


def _check_reference(s: Session, row: FilingRecord, reference: str) -> None:
    if not reference or reference != reference.strip():
        raise ConflictError("Nieprawidłowa referencja MF.")
    if row.reference_number and reference != row.reference_number:
        raise ConflictError("Próba zmiany zapisanej referencji MF.")
    other = s.scalar(
        select(FilingRecord.id).where(
            FilingRecord.env == row.env,
            FilingRecord.reference_number == reference,
            FilingRecord.id != row.id,
        )
    )
    if other is not None:
        raise ConflictError(f"Referencja MF jest już przypisana do deklaracji {other}.")


ACTIVE_FILINGS = ("submitting", "uncertain", "submitted")
DUPLICATE_CODES = (407, 411)


def requires_reconciliation(filing: Filing | FilingRecord) -> bool:
    # Starsze wersje oznaczały odpowiedź o duplikacie jako zwykłe odrzucenie.
    return filing.status in ACTIVE_FILINGS or (
        filing.status == "rejected" and filing.status_code in DUPLICATE_CODES
    )


def matched_duplicates(history: Sequence[Filing]) -> dict[int, Filing]:
    """Powiąż duplikat z jednym przyjętym XML bez zmiany historii MF."""
    duplicates = [
        f
        for f in history
        if f.status in ("submitted", "uncertain", "rejected") and f.status_code in DUPLICATE_CODES
    ]
    if not duplicates:
        return {}

    def unique_reference(f: Filing) -> bool:
        ref = f.reference_number or ""
        return bool(ref) and ref == ref.strip() and not f.shared_reference

    matches = {}
    for duplicate in duplicates:
        candidates = [
            f
            for f in history
            if f.status == "accepted"
            and f.env == duplicate.env
            and f.form == duplicate.form
            and f.year == duplicate.year
            and f.month == duplicate.month
            and f.purpose == duplicate.purpose
            and f.sha256 == duplicate.sha256
        ]
        if len(candidates) != 1 or not unique_reference(duplicate):
            continue
        original = candidates[0]
        if original.status_code != 200 or not unique_reference(original):
            continue
        try:
            if filing_xml(original) == filing_xml(duplicate):
                matches[duplicate.id] = original
        except ConflictError:
            continue
    return matches


def normalize_request_id(value: str | None, form: str, purpose: int) -> str | None:
    if value is None:
        return None
    if form != "JPK_EWP" or purpose != 0:
        raise InvalidInputError("Identyfikator żądania dotyczy tylko JPK_EWP z celem 0.")
    key = " ".join(normalize("NFKC", value).split()).upper()
    if (
        len(key) > 120
        or not any(c.isalnum() for c in key)
        or any(not c.isalnum() and c not in " .-_/:" for c in key)
    ):
        raise InvalidInputError("Nieprawidłowy identyfikator żądania EWP. Użyj do 120 znaków.")
    return key


def submission_history(
    history: Sequence[Filing], purpose: int, request_id: str | None = None
) -> list[Filing]:
    """Rozdzielaj żądania tylko wtedy, gdy oba identyfikatory są znane."""
    if purpose != 0:
        return [f for f in history if f.purpose != 0]
    return [
        f
        for f in history
        if f.purpose == 0
        and (request_id is None or f.request_id is None or f.request_id == request_id)
    ]


class FilingRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def create(
        self,
        *,
        form: str,
        year: int,
        month: int | None,
        purpose: int,
        file_path: str,
        sha256: str,
        env: str,
        expected_history: list[Filing] | None = None,
        request_id: str | None = None,
    ) -> Filing:
        request_id = normalize_request_id(request_id, form, purpose)
        now = datetime.now()
        with self._session() as s:
            _lock_writes(s)
            same_period = select(FilingRecord).where(
                FilingRecord.env == env,
                FilingRecord.form == form,
                FilingRecord.year == year,
                FilingRecord.month == month,
            )
            if purpose not in (1, 2) and not (form == "JPK_EWP" and purpose == 0):
                raise SubmissionConflictError("Nieprawidłowy cel złożenia JPK.")
            channel = submission_history(_filing_history(s, same_period), purpose)
            # Podgląd obejmuje też ostrzeżenia o tym samym XML w innych sprawach.
            if expected_history is not None and channel != expected_history:
                raise SubmissionConflictError("Historia deklaracji zmieniła się. Ponów podgląd.")
            history = submission_history(channel, purpose, request_id)
            matches = matched_duplicates(history) if purpose == 2 else {}
            for prior in history:
                if (requires_reconciliation(prior) and prior.id not in matches) or (
                    prior.status == "accepted"
                    and (
                        purpose == 1
                        or prior.sha256 == sha256
                        or (request_id is not None and prior.request_id == request_id)
                    )
                ):
                    raise SubmissionConflictError(
                        f"Sprawdź stan deklaracji {prior.id} przed wysyłką."
                    )
            r = FilingRecord(
                form=form,
                year=year,
                month=month,
                purpose=purpose,
                request_id=request_id,
                file_path=file_path,
                sha256=sha256,
                env=env,
                status="submitting",
                created_at=now,
                submitted_at=now,
            )
            s.add(r)
            s.commit()
            return _filing(r)

    def update(self, filing_id: int, **fields: object) -> Filing:
        with self._session() as s:
            _lock_writes(s)
            r = s.get(FilingRecord, filing_id)
            if r is None:
                raise LookupError(f"Brak deklaracji id={filing_id}")
            if "request_id" in fields and fields["request_id"] != r.request_id:
                raise ConflictError("Nie można zmienić identyfikatora żądania po rezerwacji.")
            if r.status in ("accepted", "rejected", "error") or r.status_code in DUPLICATE_CODES:
                return _filing(r)
            reference = fields.get("reference_number", r.reference_number)
            if isinstance(reference, str):
                _check_reference(s, r, reference)
            elif r.reference_number or reference is not None:
                raise ConflictError("Nieprawidłowa zmiana referencji MF.")
            for name, value in fields.items():
                setattr(r, name, value)
            r.updated_at = datetime.now()
            s.commit()
            return _filing(r)

    def finish(
        self,
        filing: Filing,
        *,
        accepted: bool,
        code: int | None,
        error: str | None,
        save_receipt: Callable[[], tuple[str | None, str | None]],
    ) -> tuple[Filing, bool]:
        """Zapisz decyzję raz. Późniejszy odczyt może tylko uzupełnić brakujące UPO."""
        with self._session() as s:
            _lock_writes(s)
            r = s.get(FilingRecord, filing.id)
            if r is None or r.env != filing.env or r.reference_number != filing.reference_number:
                raise ConflictError("Zmieniono referencję lub środowisko deklaracji.")
            if r.reference_number is not None:
                _check_reference(s, r, r.reference_number)
            if r.status == "accepted":
                if not accepted or r.upo_path != filing.upo_path:
                    return _filing(r), False
            elif r.status not in ACTIVE_FILINGS or r.status_code in DUPLICATE_CODES:
                return _filing(r), False
            if accepted:
                path, error = save_receipt()
                if path:
                    r.upo_path = path
            r.status = "accepted" if accepted else "rejected"
            r.status_code = code
            r.error = error
            r.updated_at = datetime.now()
            s.commit()
            return _filing(r), True

    def get_by_reference(self, reference: str, *, env: str | None = None) -> Filing | None:
        with self._session() as s:
            q = select(FilingRecord).where(FilingRecord.reference_number == reference)
            if env is not None:
                q = q.where(FilingRecord.env == env)
            matches = list(s.scalars(q.limit(2)))
            if len(matches) > 1:
                raise ConflictError("Niejednoznaczna referencja MF. Uzgodnij historię wysyłek.")
            return _filing(matches[0]) if matches else None

    def list(
        self, *, form: str | None = None, year: int | None = None, month: int | None = None
    ) -> list[Filing]:
        with self._session() as s:
            q = select(FilingRecord)
            if form:
                q = q.where(FilingRecord.form == form)
            if year is not None:
                q = q.where(FilingRecord.year == year)
            if month is not None:
                q = q.where(FilingRecord.month == month)
            return _filing_history(s, q)


# --- Zaplaty podatkow i skladek ---------------------------------------------------

PaymentType = Literal["ryczalt", "vat", "zus_health", "zus_social"]


@dataclass(frozen=True)
class TaxPayment:
    type: PaymentType
    year: int
    month: int
    amount: Decimal
    due_date: date
    paid_at: datetime | None


class TaxPaymentRepository:
    def __init__(self, session_factory: SessionFactory = get_session):
        init_db()
        self._session = session_factory

    def record(self, payment: TaxPayment) -> None:
        """Zapisz zaplate za okres (nadpisuje wczesniejszy wpis tego samego typu i okresu)."""
        values = {
            "amount": payment.amount,
            "due_date": payment.due_date,
            "paid": payment.paid_at is not None,
            "paid_at": payment.paid_at,
        }
        stmt = sqlite_insert(TaxPaymentRecord).values(
            type=payment.type,
            year=payment.year,
            month=payment.month,
            **values,
        )
        with self._session() as s:
            s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["type", "year", "month"],
                    set_=values,
                )
            )
            s.commit()

    def list(self, *, year: int | None = None) -> list[TaxPayment]:
        with self._session() as s:
            q = select(TaxPaymentRecord)
            if year is not None:
                q = q.where(TaxPaymentRecord.year == year)
            rows = s.scalars(q.order_by(TaxPaymentRecord.year, TaxPaymentRecord.month))
            return [
                TaxPayment(
                    type=r.type,  # type: ignore[arg-type]
                    year=r.year,
                    month=r.month,
                    amount=r.amount,
                    due_date=r.due_date,
                    paid_at=r.paid_at if r.paid else None,
                )
                for r in rows
            ]
