"""Przypadki uzycia: JPK_V7M / JPK_EWP — budowa, walidacja, wysylka do bramki MF, status.

Wysylka jest dwufazowa i zostawia slad w tabeli `filings` (numer referencyjny,
status, UPO), wiec po przekroczeniu czasu albo restarcie procesu `jpk status`
dokonczy sprawdzanie bez ponownej wysylki.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from lxml import etree
from pydantic import BaseModel

from jdg_ksiegowy.app.audit import audit
from jdg_ksiegowy.app.confirm import require_confirmation, sha256_hex, with_change
from jdg_ksiegowy.app.errors import (
    ConfigMissingError,
    ConflictError,
    ExternalServiceError,
    InvalidInputError,
    NotFoundError,
    SubmissionUnknownError,
)
from jdg_ksiegowy.config import DATA_DIR, settings
from jdg_ksiegowy.mf_gateway.auth import AuthorizationData
from jdg_ksiegowy.mf_gateway.client import MFGatewayClient, SubmitResult
from jdg_ksiegowy.mf_gateway.upo import UpoVerification, verify_receipt
from jdg_ksiegowy.registry.repository import (
    DUPLICATE_CODES,
    Filing,
    FilingRepository,
    InvoiceRepository,
    SubmissionConflictError,
    matched_duplicates,
    normalize_request_id,
    requires_reconciliation,
    submission_history,
)
from jdg_ksiegowy.tax.ewp import generate_jpk_ewp
from jdg_ksiegowy.tax.filing import Form, JpkFacts, latest_declaration, read_facts, recorded_facts
from jdg_ksiegowy.tax.income import income_date
from jdg_ksiegowy.tax.jpk import (
    SellerDataMissingError,
    V7mScope,
    generate_jpk_v7m,
    period_fields,
    settle_vat,
)
from jdg_ksiegowy.tax.validation import schema_name, validate_jpk
from jdg_ksiegowy.tax.vat_period import VatLedger, previous

JPK_DIR_NAME = "jpk"
STATUS_WAIT_DEFAULT = 600


class JpkBuildResult(BaseModel):
    form: Form
    scope: str | None = None
    year: int
    month: int | None
    purpose: int  # 0 = na żądanie, 1 = złożenie, 2 = korekta
    correction_no: int
    file_path: str
    invoice_count: int
    expense_count: int
    sales_net: Decimal
    sales_vat: Decimal
    vat_carry_forward: Decimal | None = None  # P_39
    vat_due: Decimal | None = None  # P_38
    vat_deductible: Decimal | None = None  # P_48
    vat_to_pay: Decimal | None = None  # P_51
    vat_surplus: Decimal | None = None  # P_62
    revenue: Decimal | None = None  # JPK_EWP: suma przychodow
    xsd_valid: bool
    xsd_errors: list[str]


def _jpk_dir() -> Path:
    return DATA_DIR / JPK_DIR_NAME


def _next_correction_path(stem: str) -> tuple[int, Path]:
    """Kolejny wolny numer korekty: _K1, _K2... — zlozony oryginal zostaje jako dowod."""
    taken = [int(p.stem.rsplit("_K", 1)[1]) for p in _jpk_dir().glob(f"{stem}_K*.xml")]
    n = max(taken, default=0) + 1
    return n, _jpk_dir() / f"{stem}_K{n}.xml"


def _build_path(stem: str, correction: bool) -> tuple[int, Path]:
    # Nie odtwarzaj pod starą nazwą także brakujących dowodów historycznych.
    reserved = {Path(f.file_path).resolve() for f in FilingRepository().list()}
    if correction:
        n, path = _next_correction_path(stem)
        while path.resolve() in reserved:
            n += 1
            path = _jpk_dir() / f"{stem}_K{n}.xml"
        return n, path
    path = _jpk_dir() / f"{stem}.xml"
    version = 1
    while path.exists() or path.resolve() in reserved:
        version += 1
        path = _jpk_dir() / f"{stem}_v{version}.xml"
    return 0, path


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(data)
    except FileExistsError as exc:
        raise ConflictError(f"Plik {path.name} już istnieje. Ponów generowanie.") from exc


def _submission_copy(xml: bytes, digest: str, env: str) -> Path:
    path = _jpk_dir() / "submitted" / env / f"{digest}.xml"
    if not path.exists():
        _write_new(path, xml)
    if path.read_bytes() != xml:
        raise ConflictError("Zapisana kopia zgłoszenia JPK jest niezgodna z wysyłanym plikiem.")
    return path.resolve()


def build_v7m(
    year: int,
    month: int,
    *,
    correction: bool = False,
    reason: str | None = None,
    scope: V7mScope = V7mScope.FULL,
) -> JpkBuildResult:
    """Wygeneruj JPK_V7M za miesiac z rejestru i zwaliduj go wzgledem XSD MF."""
    if reason and not correction:
        raise InvalidInputError(
            "Uzasadnienie (P_ORDZU) dotyczy tylko korekty", hint="Dodaj --correction."
        )
    invoices = InvoiceRepository().list(year=year, month=month, by="sale_date")
    ledger = VatLedger.load(env=settings.mf.env)
    expenses = ledger.period_expenses((year, month))
    stem = f"JPK_V7M_{year}_{month:02d}"
    number, path = _build_path(stem, correction)
    include_declaration = scope != V7mScope.RECORDS
    carry = ledger.carry_forward((year, month)) if include_declaration else Decimal(0)
    with _domain_errors():
        xml = generate_jpk_v7m(
            invoices,
            month,
            year,
            correction=number,
            expenses=expenses,
            correction_reason=reason,
            carry_forward=carry,
            scope=scope,
        )
    _write_new(path, xml.encode("utf-8"))
    sales_vat = sum((i.total_vat for i in invoices), Decimal("0"))
    settlement = settle_vat(period_fields(invoices, expenses), expenses, carry)
    check = validate_jpk(path.read_bytes())
    audit(
        "jpk.build",
        str(path.name),
        "ok" if check.valid else "error",
        {"valid": check.valid, "scope": scope},
    )
    return JpkBuildResult(
        form="JPK_V7M",
        scope=scope,
        year=year,
        month=month,
        purpose=2 if correction else 1,
        correction_no=number,
        file_path=str(path),
        invoice_count=len(invoices),
        expense_count=len(expenses),
        sales_net=sum((i.total_net for i in invoices), Decimal("0")),
        sales_vat=sales_vat,
        vat_carry_forward=carry if include_declaration else None,
        vat_due=settlement.nalezny if include_declaration else None,
        vat_deductible=settlement.naliczony if include_declaration else None,
        vat_to_pay=settlement.to_pay if include_declaration else None,
        vat_surplus=settlement.nadwyzka if include_declaration else None,
        xsd_valid=check.valid,
        xsd_errors=check.errors[:10],
    )


@contextmanager
def _domain_errors() -> Iterator[None]:
    """Bledy generatora JPK -> bledy aplikacji: brak danych w .env albo dane rejestru."""
    try:
        yield
    except SellerDataMissingError as e:
        raise ConfigMissingError(str(e), hint="Uzupełnij dane podatnika SELLER_* w .env.") from e
    except ValueError as e:
        raise InvalidInputError(str(e)) from e


def build_ewp(
    year: int,
    *,
    ryczalt_rate: Decimal | None = None,
    correction: bool = False,
    on_request: bool = False,
    date_from: date | None = None,
    date_to: date | None = None,
) -> JpkBuildResult:
    """Ewidencja roczna lub wskazany okres na żądanie według daty przychodu."""
    request_period = None
    if on_request:
        if correction or date_from is None or date_to is None:
            raise InvalidInputError("Podaj obie daty żądania bez opcji --correction.")
        if date_from > date_to or date_from.year != year or date_to.year != year:
            raise InvalidInputError(
                "Daty żądania muszą być uporządkowane i należeć do wskazanego roku."
            )
        request_period = (date_from, date_to)
    elif date_from is not None or date_to is not None:
        raise InvalidInputError("Zakres dat wymaga jawnego wyboru --on-request.")
    invoices = InvoiceRepository().list(year=year, by="income")
    stem = f"JPK_EWP_{year}"
    if request_period:
        start, end = request_period
        invoices = [inv for inv in invoices if start <= income_date(inv) <= end]
        if not invoices:
            raise InvalidInputError(
                "Brak pozycji w okresie żądania. XSD EWP wymaga dodatniej liczby wierszy."
            )
        stem = f"JPK_EWP_JPKAH_{start}_{end}"
    number, path = _build_path(stem, correction)
    with _domain_errors():
        xml = generate_jpk_ewp(
            invoices,
            year,
            ryczalt_rate=ryczalt_rate,
            correction=number,
            request_period=request_period,
        )
    _write_new(path, xml.encode("utf-8"))
    check = validate_jpk(path.read_bytes())
    revenue = sum((i.total_net for i in invoices), Decimal("0"))
    return JpkBuildResult(
        form="JPK_EWP",
        scope="on_request" if on_request else None,
        year=year,
        month=None,
        purpose=0 if on_request else (2 if correction else 1),
        correction_no=number,
        file_path=str(path),
        invoice_count=len(invoices),
        expense_count=0,
        sales_net=revenue,
        sales_vat=sum((i.total_vat for i in invoices), Decimal("0")),
        revenue=revenue,
        xsd_valid=check.valid,
        xsd_errors=check.errors[:10],
    )


class ValidationView(BaseModel):
    file_path: str
    schema_name: str
    valid: bool
    errors: list[str]


def _read_file(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError as e:
        raise NotFoundError(f"Plik nie istnieje: {path}") from e


def validate_file(path: Path) -> ValidationView:
    return _validate_xml(path, _read_file(path))


def _validate_xml(path: Path, xml: bytes) -> ValidationView:
    try:
        name = schema_name(xml)
        result = validate_jpk(xml, name)
    except (ValueError, etree.XMLSyntaxError) as e:
        raise InvalidInputError(f"To nie jest poprawny plik JPK: {e}") from e
    return ValidationView(
        file_path=str(path), schema_name=name, valid=result.valid, errors=result.errors[:10]
    )


# --- Wysylka i status ------------------------------------------------------------


class FilingView(BaseModel):
    table_columns: ClassVar[tuple[str, ...]] = (
        "period",
        "form",
        "purpose",
        "scope",
        "request_id",
        "env",
        "status",
        "duplicate_of",
        "reference_number",
        "upo_path",
        "upo_verification",
        "error",
    )

    id: int
    form: str
    period: str
    purpose: int
    scope: str | None = None
    env: str
    status: str
    reference_number: str | None
    status_code: int | None
    duplicate_of: int | None = None
    request_id: str | None = None
    upo_path: str | None
    upo_verification: UpoVerification
    error: str | None
    file_path: str
    submitted_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def of(cls, f: Filing, original: Filing | None = None) -> FilingView:
        receipt = f.upo_path
        error = f.error
        scope: str | None = None
        period = _period(f.year, f.month)
        if f.form == "JPK_V7M" or f.purpose == 0:
            try:
                facts = recorded_facts(f)
                scope = facts.scope
                if f.purpose == 0 and facts.income_period:
                    scope = "on_request"
                    period = " – ".join(day.isoformat() for day in facts.income_period)
            except (ConflictError, ConfigMissingError):
                # Odczyt decyzji MF i odzyskanie UPO działają także przy utracie XML.
                pass
        if f.shared_reference:
            error = "Niejednoznaczna referencja MF. Uzgodnij historię wysyłek."
        if f.status == "accepted" and (not receipt or not Path(receipt).is_file()):
            receipt = None
            error = error or "Brak lokalnego UPO. Sprawdź referencję i ponów jpk status."
        return cls(
            id=f.id,
            form=f.form,
            period=period,
            purpose=f.purpose,
            scope=scope,
            env=f.env,
            status=f.status,
            reference_number=f.reference_number,
            status_code=f.status_code,
            duplicate_of=original.id if original else None,
            request_id=f.request_id,
            upo_path=receipt,
            upo_verification=verify_receipt(receipt, f.env, f.reference_number),
            error=error,
            file_path=f.file_path,
            submitted_at=f.submitted_at,
            updated_at=f.updated_at,
        )


def _period(year: int, month: int | None) -> str:
    return f"{year}-{month:02d}" if month else str(year)


def _compared(repo: FilingRepository, facts: JpkFacts, env: str) -> dict[str, str] | str:
    """Obowiazujaca deklaracja do porownania: korygowana (korekta) albo za poprzedni okres."""
    if facts.purpose == 2:
        year, month = facts.year, facts.month
    elif facts.month:
        year, month = previous((facts.year, facts.month))
    else:
        year, month = facts.year - 1, None
    accepted = [
        f
        for f in repo.list(form=facts.form, year=year, month=month)
        if f.env == env and f.status == "accepted" and f.purpose != 0
    ]
    if not accepted:
        return f"brak przyjętej deklaracji za {_period(year, month)}"
    filing, prior = latest_declaration(accepted)
    before = prior.totals
    kind = " (korekta)" if filing.purpose == 2 else ""
    filed = filing.submitted_at or filing.created_at
    return {
        "deklaracja": f"{_period(year, month)}{kind}, złożona {filed:%Y-%m-%d}",
        **(
            {"zakres": " – ".join(day.isoformat() for day in prior.income_period)}
            if prior.income_period
            else {}
        ),
        **{
            tag: with_change(Decimal(before[tag]), Decimal(now))
            for tag, now in facts.totals.items()
        },
    }


def _records_summary(facts: JpkFacts, history: list[Filing]) -> dict[str, object]:
    """Korekta ewidencji nie zmienia kwot zadeklarowanych w P_*."""
    assert facts.records is not None
    accepted = [f for f in history if f.status == "accepted"]
    if not accepted:
        raise InvalidInputError("Brak przyjętej części deklaracyjnej do porównania z ewidencją.")
    declaration, prior = latest_declaration(accepted)
    for filing in accepted:
        previous_facts = prior if filing.id == declaration.id else recorded_facts(filing)
        records = previous_facts.records
        if records is not None:
            break
    else:
        raise ConflictError("Brak przyjętej ewidencji do sprawdzenia zakresu korekty.")
    if facts.records.amounts != records.amounts:
        raise ConflictError(
            "Zmieniły się sumy pól K_* względem przyjętej ewidencji.",
            hint="Sprawdź wpływ zmiany na deklarację. W razie potrzeby skoryguj obie części.",
        )
    return {
        "zakres": "ewidencja",
        **facts.records.controls,
        "poprzednio": {"ewidencja_id": filing.id, **records.controls},
        "deklaracja_bez_zmian": {"id": declaration.id, **prior.totals},
    }


def _records_note(facts: JpkFacts, env: str) -> str | None:
    """Zgoda dotyczy również różnic z aktualnymi wierszami rejestru."""
    assert facts.records is not None and facts.month is not None
    invoices = InvoiceRepository().list(year=facts.year, month=facts.month, by="sale_date")
    costs = VatLedger.load(env=env).period_expenses((facts.year, facts.month))
    purchases = [e for e in costs if e.vat_deduction_pct > 0]
    with _domain_errors():
        expected = period_fields(invoices, costs)
    expected["K_42"] = sum((e.deductible_net for e in purchases), Decimal(0))
    expected["K_43"] = sum((e.deductible_vat for e in purchases), Decimal(0))
    expected["LiczbaWierszySprzedazy"] = Decimal(
        len(invoices) + sum(1 for e in costs if e.reverse_charge)
    )
    expected["LiczbaWierszyZakupow"] = Decimal(len(purchases))
    actual = dict(facts.records.amounts)
    for key in ("LiczbaWierszySprzedazy", "LiczbaWierszyZakupow"):
        actual[key] = Decimal(facts.records.controls[key])
    differences = [
        f"{key} {actual.get(key, 0)} zamiast {expected.get(key, 0)}"
        for key in sorted(actual.keys() | expected.keys())
        if actual.get(key, 0) != expected.get(key, 0)
    ]
    return "Różnice ewidencji względem rejestru: " + ", ".join(differences) if differences else None


def _registry_note(facts: JpkFacts, env: str) -> str | None:
    """Rozbieznosc kwot pliku z rejestrem, np. deklaracja zerowa mimo faktur za okres."""
    if facts.income_period:
        start, end = facts.income_period
        invoices = [
            inv
            for inv in InvoiceRepository().list(year=facts.year, by="income")
            if start <= income_date(inv) <= end
        ]
        expected = {
            "SumaPrzychodow": sum((inv.total_net for inv in invoices), Decimal(0)),
            "LiczbaWierszy": Decimal(len(invoices)),
        }
        command = "jdg jpk build-ewp"
    else:
        assert facts.month is not None
        s = VatLedger.load(env=env).settlement((facts.year, facts.month))
        expected = {"P_38": s.nalezny, "P_48": s.naliczony, "P_51": s.to_pay, "P_62": s.nadwyzka}
        command = "jdg jpk build"
    diffs = [
        f"{tag} {facts.totals[tag]} zamiast {value}"
        for tag, value in expected.items()
        if Decimal(facts.totals[tag]) != value
    ]
    if not diffs:
        return None
    return (
        f"Kwoty w pliku różnią się od rejestru za {_period(facts.year, facts.month)}: "
        f"{', '.join(diffs)}. Przebuduj plik (`{command}`) albo uzupełnij rejestr."
    )


def _authorization() -> AuthorizationData:
    s, mf = settings.seller, settings.mf
    missing = [
        name
        for name, value in (
            ("MF_PESEL", mf.pesel),
            ("SELLER_NIP", s.nip),
            ("SELLER_FIRST_NAME", s.first_name),
            ("SELLER_LAST_NAME", s.last_name),
            ("SELLER_BIRTH_DATE", s.birth_date),
        )
        if not value
    ]
    if missing:
        raise ConfigMissingError(
            f"Brak danych autoryzujących bramki MF: {', '.join(missing)}",
            hint="Uzupełnij .env; MF_PRIOR_INCOME = przychód z PIT za rok N-2 (0 gdy brak).",
        )
    try:
        born = date.fromisoformat(s.birth_date)
    except ValueError:
        raise ConfigMissingError(
            "Nieprawidłowa SELLER_BIRTH_DATE. Wpisz datę RRRR-MM-DD."
        ) from None
    if not mf.prior_income.is_finite() or mf.prior_income < 0:
        raise ConfigMissingError("MF_PRIOR_INCOME musi być nieujemną kwotą.")
    try:
        return AuthorizationData(
            nip=s.nip,
            pesel=mf.pesel,
            first_name=s.first_name,
            last_name=s.last_name,
            birth_date=born,
            prior_year_income=mf.prior_income,
        )
    except ValueError:
        raise ConfigMissingError("Nieprawidłowy MF_PESEL. Sprawdź dane autoryzujące.") from None


def _finalize(repo: FilingRepository, filing: Filing, result: SubmitResult) -> Filing:
    """Zapisz wynik statusu MF w `filings` (i UPO na dysk przy przyjeciu)."""
    if result.pending:
        return repo.update(filing.id, status_code=result.status_code, error=result.error)

    def save_receipt() -> tuple[str | None, str | None]:
        if not result.upo_base64:
            return None, "Brak UPO w odpowiedzi MF. Ponów sprawdzenie przez jpk status."
        path = DATA_DIR / "upo" / filing.env / f"UPO_{filing.id}_{uuid4().hex}.xml"
        try:
            MFGatewayClient.save_upo(result.upo_base64, path)
        except (OSError, ValueError):
            return None, "Nie zapisano poprawnego XML UPO. Ponów sprawdzenie przez jpk status."
        return str(path), None

    saved, changed = repo.finish(
        filing,
        accepted=result.success,
        code=result.status_code,
        error=result.error,
        save_receipt=save_receipt,
    )
    if changed:
        detail = {"form": filing.form, "env": filing.env, "error": saved.error}
        if saved.status == "rejected":
            audit("jpk.rejected", filing.reference_number, "error", detail)
        else:
            if filing.status != "accepted":
                audit("jpk.accepted", filing.reference_number, "ok", detail)
            if saved.error or filing.status == "accepted":
                audit(
                    "jpk.upo", filing.reference_number, "pending" if saved.error else "ok", detail
                )
    return saved


def submit(
    path: Path,
    *,
    confirm: str | None = None,
    wait_seconds: int = STATUS_WAIT_DEFAULT,
    request_id: str | None = None,
) -> FilingView:
    """Wyslij plik JPK do bramki MF — nieodwracalne, wymaga potwierdzenia."""
    xml = _read_file(path)
    check = _validate_xml(path, xml)
    if not check.valid:
        raise InvalidInputError(
            f"{path.name} nie przechodzi walidacji XSD — bramka MF odrzuciłaby plik",
            details={"errors": check.errors},
        )
    digest = sha256_hex(xml)
    facts = read_facts(xml)
    request_id = normalize_request_id(request_id, facts.form, facts.purpose)
    repo = FilingRepository()
    env = settings.mf.env
    history = [
        f for f in repo.list(form=facts.form, year=facts.year, month=facts.month) if f.env == env
    ]
    channel = submission_history(history, facts.purpose)
    previous = submission_history(channel, facts.purpose, request_id)
    matches = matched_duplicates(previous) if facts.purpose == 2 else {}
    active = next((f for f in previous if requires_reconciliation(f) and f.id not in matches), None)
    if active:
        raise ConflictError(
            f"Deklaracja {active.id} za ten okres wymaga uzgodnienia ({active.status}).",
            hint=(
                "MF zgłosiło duplikat. Uzgodnij referencję pierwotnej deklaracji w MF."
                if active.status_code in DUPLICATE_CODES
                else "Sprawdź `jdg jpk status` przed kolejną wysyłką."
            ),
            details={"filing_id": active.id, "reference": active.reference_number, "env": env},
        )
    if any(f.sha256 == digest and f.status == "accepted" for f in previous):
        raise ConflictError(
            f"Ten plik ({path.name}) został już wysłany", hint="Sprawdź `jdg jpk status`."
        )
    if facts.purpose == 1 and any(f.status == "accepted" for f in previous):
        raise ConflictError(
            "Deklaracja za ten okres została już przyjęta przez MF",
            hint="Zbuduj korektę: `jdg jpk build ... --correction --reason ...`.",
        )
    if facts.purpose == 0:
        for prior in previous:
            if prior.status == "accepted" and request_id and prior.request_id == request_id:
                raise ConflictError(
                    "Przyjęto już EWP dla tego identyfikatora żądania w tym roku.",
                    details={"filing_id": prior.id, "reference": prior.reference_number},
                )
            if (
                prior.status == "accepted"
                and recorded_facts(prior).income_period == facts.income_period
            ):
                raise ConflictError(
                    "Przyjęto już EWP na żądanie za ten sam zakres dat.",
                    hint="Uzgodnij żądanie i referencję z operatorem.",
                    details={"filing_id": prior.id, "reference": prior.reference_number},
                )
    auth = _authorization()

    summary: dict[str, object] = {
        "formularz": facts.form,
        "NIP": f"******{auth.nip[-4:]}",
        "KodUrzedu": facts.office,
        "okres": _period(facts.year, facts.month),
        "cel": {0: "na żądanie", 1: "złożenie", 2: "korekta"}[facts.purpose],
        "DocumentType": "JPKAH" if facts.purpose == 0 else "JPK",
        "plik": str(path),
    }
    if request_id:
        summary["request_id"] = request_id
        other_requests = [
            {"request_id": f.request_id, "filing_id": f.id, "status": f.status}
            for f in history
            if f.purpose == 0
            and f.request_id
            and f.request_id != request_id
            and f.sha256 == digest
            and (f.status == "accepted" or requires_reconciliation(f))
        ]
        if other_requests:
            summary["ten_sam_plik_w_innych_sprawach"] = other_requests
    if facts.scope == V7mScope.RECORDS:
        summary.update(_records_summary(facts, previous))
        note = _records_note(facts, env)
    else:
        summary.update(facts.totals)
        if facts.purpose != 0:
            summary["poprzednio"] = _compared(repo, facts, env)
        if facts.scope:
            summary["zakres"] = (
                "deklaracja" if facts.scope == V7mScope.DECLARATION else "deklaracja i ewidencja"
            )
        note = _registry_note(facts, env)
    if facts.income_period:
        summary["zakres"] = " – ".join(day.isoformat() for day in facts.income_period)
    if note:
        summary["uwaga"] = note
    if matches:
        summary["duplikaty"] = [
            {
                "id": f.id,
                "referencja": f.reference_number,
                "przyjęte_id": matches[f.id].id,
                "przyjęta_referencja": matches[f.id].reference_number,
            }
            for f in previous
            if f.id in matches
        ]
    attempts = [(f.id, f.status, f.status_code, f.reference_number, f.sha256) for f in previous]
    consent = json.dumps([digest, summary, attempts], sort_keys=True, ensure_ascii=False)
    require_confirmation(
        action="jpk.submit",
        target=path.name,
        payload_digest=sha256_hex(consent.encode()),
        env=env,
        summary=summary,
        confirm=confirm,
    )
    client = MFGatewayClient()
    content = xml.decode("utf-8")
    proof = _submission_copy(xml, digest, env)
    try:
        filing = repo.create(
            form=facts.form,
            year=facts.year,
            month=facts.month,
            purpose=facts.purpose,
            file_path=str(proof),
            sha256=digest,
            env=env,
            expected_history=channel,
            request_id=request_id,
        )
    except SubmissionConflictError as e:
        raise ConflictError(str(e), hint="Sprawdź `jdg jpk status`.") from e

    def save_reference(reference: str) -> None:
        try:
            current = repo.update(filing.id, reference_number=reference)
        except ConflictError as exc:
            # InitUploadSigned zakończone, ale wysyłka pliku jeszcze się nie rozpoczęła.
            repo.update(filing.id, status="error", error=str(exc))
            audit(
                "jpk.submit",
                path.name,
                "error",
                {"env": env, "filing_id": filing.id, "reference": reference, "error": str(exc)},
            )
            raise
        if current.status != "submitting" or current.reference_number != reference:
            raise SubmissionConflictError("Zmieniono stan deklaracji przed wysyłką pliku.")

    def before_finish(reference: str) -> None:
        # Zapis musi być trwały zanim żądanie opuści proces.
        current = repo.update(filing.id, status="uncertain", reference_number=reference)
        if current.status != "uncertain":
            raise SubmissionConflictError("Zmieniono stan deklaracji przed FinishUpload.")

    try:
        uploaded = asyncio.run(
            client.upload(
                content,
                auth,
                xml_filename=path.name,
                on_reference=save_reference,
                before_finish=before_finish,
            )
        )
    except ConflictError:
        raise
    except Exception as e:
        raise SubmissionUnknownError(
            "Przerwana wysyłka JPK. Ponowienie jest zablokowane.",
            hint="Sprawdź `jdg jpk status`.",
            details={"filing_id": filing.id},
        ) from e
    if not uploaded.success or not uploaded.reference_number:
        status_name = "error" if uploaded.not_submitted else "uncertain"
        fields = (
            {"reference_number": uploaded.reference_number} if uploaded.reference_number else {}
        )
        saved = repo.update(filing.id, status=status_name, error=uploaded.error, **fields)
        if not uploaded.not_submitted:
            audit("jpk.submit", path.name, "pending", {"env": env, "filing_id": filing.id})
            raise SubmissionUnknownError(
                "Nie potwierdzono odbioru JPK. Ponowienie jest zablokowane.",
                hint="Sprawdź `jdg jpk status`.",
                details={"filing_id": filing.id, "reference": saved.reference_number},
            )
        audit("jpk.submit", path.name, "error", {"env": env, "error": uploaded.error})
        raise ExternalServiceError(
            f"Wysyłka do bramki MF nie powiodła się: {uploaded.error}",
            details={"filing_id": filing.id},
        )
    filing = repo.update(filing.id, status="submitted", reference_number=uploaded.reference_number)
    audit("jpk.submit", path.name, "ok", {"env": env, "reference": uploaded.reference_number})
    result = asyncio.run(
        client.wait_for_status(uploaded.reference_number, timeout_sec=wait_seconds)
    )
    return FilingView.of(_finalize(repo, filing, result))


def status(
    *,
    reference: str | None = None,
    form: str | None = None,
    year: int | None = None,
    month: int | None = None,
    wait_seconds: int = 0,
) -> list[FilingView]:
    """Status zlozonych deklaracji; niezakonczone dopytuje w bramce MF."""
    repo = FilingRepository()
    client = MFGatewayClient()
    if reference:
        found = repo.get_by_reference(reference, env=client.env)
        if found is None:
            raise NotFoundError(f"Brak deklaracji o referencji {reference} w {client.env}")
        filings = [found]
    else:
        filings = [f for f in repo.list(form=form, year=year, month=month) if f.env == client.env]
    out = []
    for f in filings:
        missing_receipt = f.status == "accepted" and (
            not f.upo_path or not Path(f.upo_path).is_file()
        )
        if (
            f.reference_number
            and not f.shared_reference
            and f.status_code not in DUPLICATE_CODES
            and (f.status in ("submitted", "uncertain") or missing_receipt)
        ):
            result = asyncio.run(
                client.wait_for_status(f.reference_number, timeout_sec=wait_seconds)
                if wait_seconds
                else client.check_status(f.reference_number)
            )
            f = _finalize(repo, f, result)
        out.append(f)
    peers = out
    if reference and out[0].status_code in DUPLICATE_CODES:
        duplicate = out[0]
        peers = [
            row
            for row in repo.list(form=duplicate.form, year=duplicate.year, month=duplicate.month)
            if row.env == duplicate.env
        ]
    matches = matched_duplicates(peers)
    return [FilingView.of(row, matches.get(row.id)) for row in out]
