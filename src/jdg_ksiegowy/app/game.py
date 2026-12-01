"""Przypadki uzycia: faktury ze sprzedazy w grze Powiatowka (API operatora gry).

Gra zatwierdza faktury do zamowien oplaconych karta (Stripe). jdg je wystawia (numer z serii,
XML FA(3), DOCX), wysyla do KSeF i odsyla grze numer, numer KSeF i kod QR — PDF i e-mail do
nabywcy robi gra. Wystawienie i wysylka sa nieodwracalne, wiec `sync` dziala dwufazowo, a token
obejmuje cala partie: inna lista faktur w grze, inne numery albo kwoty — nowe podsumowanie.

Idempotencja: identyfikator faktury z gry trafia do rejestru (`external_id`, unikalny), wiec
kolejny przebieg — po awarii albo nieudanym zgloszeniu w grze — niczego nie wystawia drugi raz,
tylko konczy brakujace kroki (wysylka do KSeF, zgloszenie w grze). Zgloszenie idzie zawsze
z numerem KSeF: faktura przyjeta przez KSeF bez numeru czeka na `jdg ksef backfill --apply`
i nastepny `sync`. Odmowe zgloszenia (HTTP 409 — sprzedaz w grze zmieniona albo anulowana)
zapisujemy w dzienniku i nie ponawiamy: to wymaga recznej korekty w jdg i KSeF.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from lxml import etree
from pydantic import BaseModel, Field, ValidationError

from jdg_ksiegowy.app import ksef as ksef_app
from jdg_ksiegowy.app.audit import audit, logged
from jdg_ksiegowy.app.confirm import require_confirmation, sha256_hex
from jdg_ksiegowy.app.errors import (
    AppError,
    ConfigMissingError,
    ExternalServiceError,
    NotFoundError,
)
from jdg_ksiegowy.app.invoices import CORRECTION_PREFIX, correction_of, get_invoice, store_new
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.invoice.generator_xml import generate_invoice_xml
from jdg_ksiegowy.invoice.models import Invoice, InvoiceKind, InvoiceStatus
from jdg_ksiegowy.ksef.client import KSeFClient
from jdg_ksiegowy.ksef.qr import qr_svg, verification_url
from jdg_ksiegowy.powiatowka.client import (
    GameInvoice,
    IssuedReport,
    PowiatowkaClient,
    PowiatowkaError,
)
from jdg_ksiegowy.powiatowka.mapping import (
    ZERO,
    NotIssuableError,
    buyer_of,
    difference_lines,
    gross_by_key,
    invoice_lines,
    items_by_key,
    pln,
    zl,
)
from jdg_ksiegowy.registry.repository import FilingRepository, InvoiceRepository

EXTERNAL_PREFIX = "powiatowka:"
CONFLICT = "game.conflict"  # wpis dziennika: gra odrzucila zgloszenie (409), nie ponawiamy
WARSAW = ZoneInfo("Europe/Warsaw")

Action = Literal["issue", "send", "report", "wait", "conflict", "fail"]
Outcome = Literal["issued", "reported", "waiting", "conflict", "failed", "error"]
ACTING: tuple[Action, ...] = ("issue", "send", "report", "fail")  # zmieniaja stan / wysylaja

ROUNDING = (
    "Brutto w XML FA(3) ({xml} zł) różni się od kwoty z gry ({gross} zł) przez zaokrąglenie VAT "
    "— wystaw fakturę ręcznie metodą od brutto (art. 106e ust. 7–8 ustawy o VAT)."
)
SPLIT = (
    "Korekty o {gross} zł nie da się odtworzyć, licząc VAT od netto: jdg wyliczy netto {net} "
    "i VAT {vat} zł, gra podaje {game_net} i {game_vat} zł. Wystaw ją ręcznie (metoda od brutto, "
    "art. 106e ust. 7–8 ustawy o VAT)."
)
SALE_SPLIT = (
    "Netto i VAT w jdg ({net}/{vat} zł) różnią się od faktury w grze ({game_net}/{game_vat} zł), "
    "a PDF dla nabywcy przygotowuje gra ze swoich kwot. Wystaw ją ręcznie (metoda od brutto, "
    "art. 106e ust. 7–8 ustawy o VAT)."
)
WAIT_FOR_NUMBER = (
    "KSeF przyjął fakturę {number}, numer KSeF jeszcze nienadany — po `jdg ksef backfill "
    "--apply` uruchom ponownie `jdg game sync`, który zgłosi ją w grze."
)
PENDING_NOTE = (
    "`jdg game sync` (po potwierdzeniu podsumowania) wystawi `issue` (numer planowany — "
    "ostateczny nadaje zapis), wyśle do KSeF `send`, zgłosi w grze `report` i odeśle grze "
    "przyczynę `fail`. `wait`: czeka na numer KSeF. `conflict`: gra odrzuciła zgłoszenie — "
    "popraw ręcznie w jdg i KSeF."
)
SUMMARY_NOTE = (
    "Sprzedaży bez faktur ani zwrotów jdg nie księguje jeszcze w JPK_V7M — ujmij je w ewidencji "
    "ręcznie. Zwrot Stripe to jedna narastająca kwota na płatność (od first_at do last_at). "
    "Faktury z gry wystawione przez `jdg game sync` są w rejestrze i trafiają do JPK."
)
SYNC_NOTES: dict[Outcome, str] = {
    "waiting": "Faktury bez numeru KSeF: `jdg ksef backfill --apply`, potem `jdg game sync`.",
    "conflict": "Konflikty z grą wymagają ręcznej korekty w jdg i KSeF; jdg ich nie ponawia.",
    "error": "Błąd jednej faktury nie wstrzymał pozostałych; `jdg game sync` dokończy brakujące "
    "kroki bez ponownego wystawiania.",
}


class GameInvoiceView(BaseModel):
    """Faktura z gry i to, co zrobi z nia `jdg game sync`."""

    table_columns: ClassVar[tuple[str, ...]] = (
        "action",
        "number",
        "buyer",
        "gross",
        "sale_date",
        "requested_at",
        "problem",
    )

    id: str
    kind: str | None
    action: Action
    number: str | None  # numer jdg: planowany (issue) albo nadany wczesniej
    corrects: str | None
    buyer: str | None
    buyer_nip: str | None
    gross: Decimal | None
    sale_date: date | None
    requested_at: date | None  # nabywca poprosil o fakture po sprzedazy
    ksef_number: str | None
    problem: str | None
    warnings: list[str] = Field(default_factory=list)


class GamePendingView(BaseModel):
    source: str
    ksef_env: str
    count: int
    to_issue: int
    to_report: int
    waiting: int
    conflicts: int
    to_fail: int
    gross_to_issue: Decimal
    invoices: list[GameInvoiceView]
    note: str


class GameSyncItem(BaseModel):
    table_columns: ClassVar[tuple[str, ...]] = (
        "outcome",
        "number",
        "buyer",
        "gross",
        "ksef_number",
        "message",
    )

    id: str
    outcome: Outcome
    number: str | None
    buyer: str | None
    gross: Decimal | None
    ksef_number: str | None
    message: str | None


class GameSyncView(BaseModel):
    env: str
    issued: int
    reported: int
    waiting: int
    conflicts: int
    failed: int
    errors: int
    invoices: list[GameSyncItem]
    note: str | None


class GameSaleView(BaseModel):
    table_columns: ClassVar[tuple[str, ...]] = ("date", "source", "gross", "net", "vat", "order")

    date: date
    source: str
    order: str
    gross: Decimal
    net: Decimal
    vat: Decimal
    currency: str


class GameRefundView(BaseModel):
    table_columns: ClassVar[tuple[str, ...]] = (
        "first_at",
        "last_at",
        "source",
        "total",
        "net",
        "vat",
        "status",
        "order",
    )

    first_at: date
    last_at: date
    source: str
    order: str
    total: Decimal
    net: Decimal
    vat: Decimal
    currency: str
    status: str


class GameSalesView(BaseModel):
    month: str
    rate: Decimal
    count: int
    gross: Decimal
    net: Decimal
    vat: Decimal
    refunds_gross: Decimal
    refunds_net: Decimal
    refunds_vat: Decimal
    sales: list[GameSaleView]
    refunds: list[GameRefundView]
    note: str


# --- plan partii ---------------------------------------------------------------------------


class _PostponedError(Exception):
    """Faktury jeszcze nie da sie wystawic, ale nie jest bledna (np. czeka na numer KSeF)."""


@dataclass
class _Step:
    """Faktura z gry i czynnosc, ktora wykona faza druga `sync`."""

    id: UUID
    action: Action
    game: GameInvoice | None  # None: faktura z API nie przeszla walidacji
    invoice: Invoice | None = None  # planowana (issue) albo z rejestru jdg
    problem: str | None = None
    warnings: list[str] = field(default_factory=list)

    def fingerprint(self) -> dict[str, Any]:
        """Co dokladnie zrobi faza druga — wchodzi do skrotu tokenu zgody."""
        if self.invoice is None:
            return {"id": str(self.id), "action": self.action, "problem": self.problem}
        invoice = self.invoice.model_dump(mode="json", exclude={"id", "docx_path", "xml_path"})
        return {"id": str(self.id), "action": self.action, "invoice": invoice}


def _plan(raw: list[Any], today: date) -> list[_Step]:
    repo = InvoiceRepository()
    taken: Counter[InvoiceKind] = Counter()  # numery zaplanowane w tej partii, per seria
    return [_plan_one(item, repo, taken, today) for item in raw]


def _plan_one(raw: Any, repo: InvoiceRepository, taken: Counter[InvoiceKind], today: date) -> _Step:
    try:
        game = GameInvoice.model_validate(raw)
    except ValidationError as e:
        return _invalid(raw, e)
    stored = repo.find_external(EXTERNAL_PREFIX + str(game.id))
    if stored is not None:
        return _resume(game, stored)
    try:
        invoice = _prepare(game, repo, taken, today)
    except NotIssuableError as e:
        return _Step(game.id, "fail", game, problem=str(e))
    except _PostponedError as e:
        return _Step(game.id, "wait", game, problem=str(e))
    return _Step(game.id, "issue", game, invoice, warnings=_warnings(game, invoice))


def _invalid(raw: Any, error: ValidationError) -> _Step:
    """Faktura z API niezgodna z kontraktem: odrzucamy ja, jesli ma identyfikator."""
    try:
        invoice_id = UUID(str(raw["id"]))
    except (TypeError, KeyError, ValueError):
        raise ExternalServiceError("API gry zwróciło fakturę bez poprawnego `id`") from error
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    problem = f"Nieprawidłowe dane faktury w API gry ({where}): {first['msg']}."
    return _Step(invoice_id, "fail", None, problem=problem)


def _resume(game: GameInvoice, invoice: Invoice) -> _Step:
    """Faktura juz w rejestrze jdg (poprzedni przebieg): tylko brakujace kroki."""
    if invoice.ksef_number and logged(CONFLICT, invoice.number):
        return _Step(game.id, "conflict", game, invoice, problem=_conflict(invoice))
    if invoice.ksef_number:
        return _Step(game.id, "report", game, invoice)
    if invoice.ksef_reference:
        problem = WAIT_FOR_NUMBER.format(number=invoice.number)
        return _Step(game.id, "wait", game, invoice, problem=problem)
    return _Step(game.id, "send", game, invoice)


def _next_number(repo: InvoiceRepository, kind: InvoiceKind, on: date, skip: int = 0) -> str:
    """Numer z serii jdg: faktura jak `invoice issue`, korekta jak `invoice correct`."""
    if kind is InvoiceKind.KOR:
        return repo.next_number(on.month, on.year, prefix=CORRECTION_PREFIX, skip=skip)
    return repo.next_number(on.month, on.year, skip=skip)


def _prepare(
    game: GameInvoice, repo: InvoiceRepository, taken: Counter[InvoiceKind], today: date
) -> Invoice:
    if game.currency != "PLN":
        raise NotIssuableError(f"Waluta {game.currency}: z gry jdg wystawia tylko faktury w PLN.")
    kind = InvoiceKind.KOR if game.kind == "correction" else InvoiceKind.VAT
    number = _next_number(repo, kind, today, skip=taken[kind])
    if kind is InvoiceKind.KOR:
        invoice = _correction(game, repo, number, today)
    else:
        invoice = _sale(game, number, today)
    _check_xml(invoice)
    taken[kind] += 1  # numer zajety dopiero, gdy faktura przeszla wszystkie kontrole
    return invoice


def _local(moment: datetime) -> datetime:
    """Czas z API gry (ISO, zwykle UTC) jako czas polski bez strefy — jak reszta rejestru."""
    return moment.astimezone(WARSAW).replace(tzinfo=None) if moment.tzinfo else moment


def _sale(game: GameInvoice, number: str, today: date) -> Invoice:
    if game.paid_at is None:
        raise NotIssuableError(
            "Brak daty zapłaty (paidAt) — z gry wystawiamy faktury tylko do opłaconych zamówień."
        )
    items_gross = sum(item.gross for item in game.items)
    if items_gross != game.gross:
        raise NotIssuableError(
            f"Suma pozycji ({zl(pln(items_gross))} zł) różni się od kwoty faktury "
            f"({zl(pln(game.gross))} zł)."
        )
    paid = _local(game.paid_at)
    invoice = Invoice(
        number=number,
        issue_date=today,
        sale_date=game.sale_date,
        payment_due=paid.date(),
        buyer=buyer_of(game.buyer),
        items=invoice_lines(game.items),
        status=InvoiceStatus.PAID,
        paid_at=paid,
        payment_method="card",
        external_id=EXTERNAL_PREFIX + str(game.id),
    )
    # PDF dla nabywcy robi gra z wlasnych kwot: inny podzial w KSeF dalby dwa rozne dokumenty.
    # Przy jednej pozycji (tak wystawia gra) podzial zgadza sie zawsze, gdy brutto pasuje.
    if (invoice.total_net, invoice.total_vat) != (pln(game.net), pln(game.vat)):
        raise NotIssuableError(
            SALE_SPLIT.format(
                net=zl(invoice.total_net),
                vat=zl(invoice.total_vat),
                game_net=zl(pln(game.net)),
                game_vat=zl(pln(game.vat)),
            )
        )
    return invoice


def _correction(game: GameInvoice, repo: InvoiceRepository, number: str, today: date) -> Invoice:
    """Korekta z pozycjami roznicowymi: stan po (z gry) minus stan przed (z rejestru jdg)."""
    ref = game.corrects
    if ref is None:
        raise NotIssuableError("Korekta bez danych faktury korygowanej (corrects).")
    original = repo.get(ref.number)
    if original is None or original.external_id != EXTERNAL_PREFIX + str(ref.id):
        raise NotIssuableError(
            f"Faktury korygowanej {ref.number} z tej sprzedaży nie ma w rejestrze jdg."
        )
    if original.kind is InvoiceKind.KOR:
        raise NotIssuableError(f"{ref.number} to korekta — koryguje się fakturę pierwotną.")
    if not original.ksef_number:
        raise _PostponedError(f"Faktura korygowana {ref.number} nie ma jeszcze numeru KSeF.")
    before = gross_by_key(original, *repo.corrections_of(original.number))
    before_total = sum(before.values(), ZERO)
    if before_total != pln(ref.before.gross):
        raise NotIssuableError(
            f"Stan przed korektą w grze ({zl(pln(ref.before.gross))} zł) różni się od rejestru "
            f"jdg ({zl(before_total)} zł: {ref.number} z dotychczasowymi korektami)."
        )
    after = items_by_key(game.items)
    after_total = sum(after.values(), ZERO)
    if after_total - before_total != pln(game.gross):
        raise NotIssuableError(
            f"Pozycje po korekcie ({zl(after_total)} zł) minus stan przed ({zl(before_total)} zł) "
            f"nie dają kwoty korekty ({zl(pln(game.gross))} zł)."
        )
    lines = difference_lines(before, after)
    if not lines:
        raise NotIssuableError("Korekta nie zmienia kwot — korektę samych danych wystaw ręcznie.")
    correction = correction_of(
        original, lines, number=number, issue=today, reason=game.reason or "Korekta"
    )
    if (correction.total_net, correction.total_vat) != (pln(game.net), pln(game.vat)):
        raise NotIssuableError(
            SPLIT.format(
                gross=zl(pln(game.gross)),
                net=zl(correction.total_net),
                vat=zl(correction.total_vat),
                game_net=zl(pln(game.net)),
                game_vat=zl(pln(game.vat)),
            )
        )
    paid = _local(game.paid_at) if game.paid_at else None
    return correction.model_copy(
        update={
            "payment_method": "card",
            "paid_at": paid,
            "status": InvoiceStatus.PAID if paid else InvoiceStatus.GENERATED,
            "external_id": EXTERNAL_PREFIX + str(game.id),
        }
    )


def _check_xml(invoice: Invoice) -> None:
    """XML FA(3) w pamieci: walidacja XSD (ksef2) i brutto P_15 rowne kwocie z gry."""
    try:
        xml = generate_invoice_xml(invoice)
    except ValueError as e:  # ksef2: dane niezgodne ze schematem FA(3)
        raise NotIssuableError(f"Dane faktury nie przechodzą walidacji FA(3): {e}") from e
    p15 = Decimal(etree.fromstring(xml.encode()).findtext(".//{*}P_15") or "0")
    if p15 != invoice.total_gross:  # jdg zaokragla VAT polowkowo do parzystej, FA(3) w gore
        raise NotIssuableError(ROUNDING.format(xml=zl(p15), gross=zl(invoice.total_gross)))


def _warnings(game: GameInvoice, invoice: Invoice) -> list[str]:
    warnings = []
    if game.buyer.kind == "company" and game.buyer.vat_active is False:
        warnings.append("Nabywca nie jest czynnym podatnikiem VAT (wg sprawdzenia w grze).")
    sale = game.sale_date
    if game.requested_at:
        asked = _local(game.requested_at).date()
        if (asked.year, asked.month) > (sale.year, sale.month):
            warnings.append(
                f"Faktura na żądanie z {asked:%d.%m.%Y} do sprzedaży z {sale:%m/%Y} — ta sprzedaż "
                f"mogła już trafić do zestawienia bez faktur (`jdg game summary --month "
                f"{sale:%Y-%m}`); nie wykazuj jej dwa razy."
            )
    if _jpk_filed(invoice.sale_date):
        warnings.append(
            f"JPK_V7M za {invoice.sale_date:%m/%Y} jest już złożony — faktura z tą datą "
            "sprzedaży wymaga jego korekty."
        )
    return warnings


def _jpk_filed(on: date) -> bool:
    filings = FilingRepository().list(form="JPK_V7M", year=on.year, month=on.month)
    return any(f.env == settings.mf.env and f.status in ("submitted", "accepted") for f in filings)


# --- odczyt i podglad ------------------------------------------------------------------------


def _require_seller() -> None:
    """Bez danych sprzedawcy XML FA(3) nie przejdzie walidacji — to nie wina faktur z gry."""
    seller = settings.seller
    missing = [
        name
        for name, value in (
            ("SELLER_NAME", seller.name),
            ("SELLER_NIP", seller.nip),
            ("SELLER_ADDRESS", seller.address),
        )
        if not value
    ]
    if missing:
        raise ConfigMissingError(
            f"Brak danych sprzedawcy: {', '.join(missing)}", hint="Uzupełnij .env."
        )


def _api() -> PowiatowkaClient:
    config = settings.powiatowka
    if not config.is_configured():
        raise ConfigMissingError(
            "Powiatówka nie skonfigurowana", hint="Ustaw POWIATOWKA_URL i POWIATOWKA_TOKEN w .env."
        )
    if not config.is_secure():
        raise ConfigMissingError(
            "POWIATOWKA_URL musi zaczynać się od https://",
            hint="Token operatora nie może iść otwartym tekstem (http:// tylko dla localhost).",
        )
    return PowiatowkaClient(config.url, config.token)


def _api_error(error: PowiatowkaError) -> AppError:
    if error.status in (401, 403):
        return ConfigMissingError(
            str(error), hint="Gra odrzuciła token — sprawdź POWIATOWKA_TOKEN."
        )
    return ExternalServiceError(str(error), hint="Sprawdź POWIATOWKA_URL i dostępność gry.")


def _fetch(api: PowiatowkaClient) -> list[Any]:
    try:
        return api.pending_invoices()
    except PowiatowkaError as e:
        raise _api_error(e) from e


def _view(step: _Step) -> GameInvoiceView:
    game, invoice = step.game, step.invoice
    corrects = game.corrects.number if game and game.corrects else None
    return GameInvoiceView(
        id=str(step.id),
        kind=game.kind if game else None,
        action=step.action,
        number=invoice.number if invoice else None,
        corrects=corrects,
        buyer=game.buyer.name if game else None,
        buyer_nip=game.buyer.nip if game else None,
        gross=pln(game.gross) if game else None,
        sale_date=game.sale_date if game else None,
        requested_at=_local(game.requested_at).date() if game and game.requested_at else None,
        ksef_number=invoice.ksef_number if invoice else None,
        problem=step.problem,
        warnings=step.warnings,
    )


def pending() -> GamePendingView:
    """Faktury zatwierdzone w grze i to, co zrobi z nimi `sync` — bez zmian w rejestrze i grze."""
    _require_seller()
    with _api() as api:
        steps = _plan(_fetch(api), date.today())
    actions = Counter(step.action for step in steps)
    planned = [s.invoice.total_gross for s in steps if s.action == "issue" and s.invoice]
    return GamePendingView(
        source=settings.powiatowka.url,
        ksef_env=settings.ksef.env,
        count=len(steps),
        to_issue=actions["issue"] + actions["send"],
        to_report=actions["report"],
        waiting=actions["wait"],
        conflicts=actions["conflict"],
        to_fail=actions["fail"],
        gross_to_issue=sum(planned, ZERO),
        invoices=[_view(step) for step in steps],
        note=PENDING_NOTE,
    )


# --- wykonanie (faza druga) --------------------------------------------------------------------


def _buyer_label(game: GameInvoice | None) -> str:
    if game is None:
        return "nabywca nieznany"
    nip = game.buyer.nip
    return f"{game.buyer.name} ({f'NIP {nip}' if nip else 'osoba prywatna'})"


def _describe(step: _Step) -> str:
    """Jedna linia panelu zgody: numer, nabywca, kwota i ewentualna przyczyna lub uwagi."""
    invoice, game = step.invoice, step.game
    head = str(step.id)
    if invoice is not None:
        head = invoice.number
        if invoice.corrected_number:
            head += f" (korekta {invoice.corrected_number})"
    gross = invoice.total_gross if invoice else (pln(game.gross) if game else None)
    text = f"{head}: {_buyer_label(game)}" + (f", {zl(gross)} zł" if gross is not None else "")
    notes = [step.problem] if step.problem else step.warnings
    return f"{text} — {' '.join(notes)}" if notes else text


def _summary(steps: list[_Step], env: str) -> dict[str, Any]:
    groups: dict[str, Action] = {
        "do_wystawienia": "issue",
        "do_wyslania_ksef": "send",
        "do_zgloszenia_w_grze": "report",
        "odrzucone": "fail",
        "czeka_na_numer_ksef": "wait",
        "konflikt_z_gra": "conflict",
    }
    summary: dict[str, Any] = {"gra": settings.powiatowka.url}
    for key, action in groups.items():
        lines = [_describe(step) for step in steps if step.action == action]
        if lines:
            summary[key] = lines
    planned = [s.invoice.total_gross for s in steps if s.action == "issue" and s.invoice]
    summary["brutto_do_wystawienia"] = str(sum(planned, ZERO))
    if env != "prod":
        summary["uwaga"] = (
            f"KSeF w środowisku {env}: numery KSeF i kody QR nie będą ważne, a gra wyśle je "
            "nabywcom."
        )
    return summary


def _digest(steps: list[_Step]) -> str:
    """Skrot partii: inna lista faktur, numery albo kwoty — inny token zgody."""
    payload = json.dumps([step.fingerprint() for step in steps], sort_keys=True)
    return sha256_hex(payload.encode())


def _item(
    step: _Step, outcome: Outcome, invoice: Invoice | None = None, message: str | None = None
) -> GameSyncItem:
    game = step.game
    return GameSyncItem(
        id=str(step.id),
        outcome=outcome,
        number=invoice.number if invoice else None,
        buyer=game.buyer.name if game else None,
        gross=invoice.total_gross if invoice else (pln(game.gross) if game else None),
        ksef_number=invoice.ksef_number if invoice else None,
        message=message,
    )


def _conflict(invoice: Invoice) -> str:
    return (
        f"Gra odrzuciła zgłoszenie faktury {invoice.number} (KSeF {invoice.ksef_number}): "
        "sprzedaż w grze zmieniono lub anulowano po pobraniu faktury. Popraw to ręcznie w jdg "
        "i KSeF (np. korektą) — jdg nie ponawia tego zgłoszenia."
    )


def _store(planned: Invoice) -> Invoice:
    """Zapis pod kolejnym wolnym numerem serii — bez luki, gdy wczesniejsza faktura wypadla."""
    number = _next_number(InvoiceRepository(), planned.kind, planned.issue_date)
    return store_new(planned.model_copy(update={"number": number}))


def _report(
    step: _Step, invoice: Invoice, api: PowiatowkaClient, env: str, outcome: Outcome
) -> GameSyncItem:
    """Zgloszenie w grze: numer jdg, numer KSeF i kod QR weryfikacji (KOD I)."""
    if not invoice.xml_path or not Path(invoice.xml_path).exists():
        raise NotFoundError(f"Brak pliku XML FA(3) faktury {invoice.number}")
    xml = Path(invoice.xml_path).read_bytes()
    url = verification_url(settings.seller.nip, invoice.issue_date, xml, env)
    report = IssuedReport(
        number=invoice.number,
        ksef_number=invoice.ksef_number,
        issue_date=invoice.issue_date,
        qr_url=url,
        qr_svg=qr_svg(url),
    )
    try:
        api.report_issued(step.id, report)
    except PowiatowkaError as e:
        if e.status != 409:
            raise
        audit(CONFLICT, invoice.number, "refused", {"id": str(step.id), "error": str(e)})
        return _item(step, "conflict", invoice, _conflict(invoice))
    audit("game.issued", invoice.number, "ok", {"id": str(step.id), "ksef": invoice.ksef_number})
    return _item(step, outcome, invoice)


def _send(step: _Step, invoice: Invoice, api: PowiatowkaClient, client: KSeFClient) -> GameSyncItem:
    result = ksef_app.send_approved(invoice.number, client)
    if result.pending:
        return _item(step, "waiting", invoice, WAIT_FOR_NUMBER.format(number=invoice.number))
    return _report(step, get_invoice(invoice.number), api, client.env, "issued")


def _reject(step: _Step, api: PowiatowkaClient) -> GameSyncItem:
    """Faktura, ktorej jdg nie wystawi: przyczyna trafia do operatora gry."""
    problem = step.problem or "Nieznana przyczyna."
    try:
        api.report_failed(step.id, problem)
    except PowiatowkaError as e:
        return _item(step, "error", message=f"{problem} (zgłoszenie w grze nieudane: {e})")
    audit("game.failed", str(step.id), "ok", {"error": problem})
    return _item(step, "failed", message=problem)


def _run(step: _Step, api: PowiatowkaClient, client: KSeFClient) -> GameSyncItem:
    if step.action == "fail":
        return _reject(step, api)
    if step.action == "wait":
        return _item(step, "waiting", step.invoice, step.problem)
    if step.action == "conflict":
        return _item(step, "conflict", step.invoice, step.problem)
    assert step.invoice is not None  # issue/send/report zawsze maja fakture
    if step.action == "report":
        return _report(step, step.invoice, api, client.env, "reported")
    invoice = _store(step.invoice) if step.action == "issue" else step.invoice
    return _send(step, invoice, api, client)


def _execute(step: _Step, api: PowiatowkaClient, client: KSeFClient) -> GameSyncItem:
    try:
        return _run(step, api, client)
    except Exception as e:  # izolacja bledu jednej faktury w przebiegu wsadowym
        audit("game.sync", str(step.id), "error", {"error": str(e)})
        stored = InvoiceRepository().find_external(EXTERNAL_PREFIX + str(step.id))
        return _item(step, "error", stored, str(e))


def sync(*, confirm: str | None = None) -> GameSyncView:
    """Wystaw faktury z gry, wyslij do KSeF i zglos w grze — dwufazowo, token na cala partie."""
    _require_seller()
    client = ksef_app.configured_client()
    with _api() as api:
        steps = _plan(_fetch(api), date.today())
        acting = [step for step in steps if step.action in ACTING]
        if acting:
            require_confirmation(
                action="game.sync",
                target=settings.powiatowka.url,
                payload_digest=_digest(acting),
                env=client.env,
                summary=_summary(steps, client.env),
                confirm=confirm,
            )
        items = [_execute(step, api, client) for step in steps]
    outcomes = Counter(item.outcome for item in items)
    notes = [note for outcome, note in SYNC_NOTES.items() if outcomes[outcome]]
    return GameSyncView(
        env=client.env,
        issued=outcomes["issued"],
        reported=outcomes["reported"],
        waiting=outcomes["waiting"],
        conflicts=outcomes["conflict"],
        failed=outcomes["failed"],
        errors=outcomes["error"],
        invoices=items,
        note=" ".join(notes) or None,
    )


# --- zestawienie sprzedazy bez faktur ----------------------------------------------------------


def sales_summary(month: str) -> GameSalesView:
    """Sprzedaz w grze bez faktur (B2C) i zwroty za miesiac — do ujecia recznie, poza JPK jdg."""
    with _api() as api:
        try:
            data = api.sales_summary(month)
        except PowiatowkaError as e:
            raise _api_error(e) from e
    refunds = data.refunds
    return GameSalesView(
        month=data.month,
        rate=Decimal(data.rate),
        count=len(data.entries),
        gross=pln(data.totals.gross),
        net=pln(data.totals.net),
        vat=pln(data.totals.vat),
        refunds_gross=pln(sum(r.total for r in refunds)),
        refunds_net=pln(sum(r.net for r in refunds)),
        refunds_vat=pln(sum(r.vat for r in refunds)),
        sales=[
            GameSaleView(
                date=e.date,
                source=e.source,
                order=e.order,
                gross=pln(e.gross),
                net=pln(e.net),
                vat=pln(e.vat),
                currency=e.currency,
            )
            for e in data.entries
        ],
        refunds=[
            GameRefundView(
                first_at=r.first_at,
                last_at=r.last_at,
                source=r.source,
                order=r.order,
                total=pln(r.total),
                net=pln(r.net),
                vat=pln(r.vat),
                currency=r.currency,
                status=r.status,
            )
            for r in refunds
        ],
        note=SUMMARY_NOTE,
    )
