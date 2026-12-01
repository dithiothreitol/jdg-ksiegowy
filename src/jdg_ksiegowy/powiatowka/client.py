"""Klient API operatora gry Powiatowka.

- GET  /api/operator/invoices                    -> faktury zatwierdzone w grze, do wystawienia,
- POST /api/operator/invoices/{id}/issued        -> numer jdg, numer KSeF, kod QR (powtorzenie
  z tym samym numerem jest bezpieczne; inny numer albo zmieniona sprzedaz -> HTTP 409),
- POST /api/operator/invoices/{id}/failed        -> przyczyna, dla ktorej jdg nie wystawi faktury,
- GET  /api/operator/sales-summary?month=RRRR-MM -> sprzedaz miesiaca bez faktur i zwroty.

Kwoty w groszach (int), brutto z VAT w srodku. Autoryzacja: `Authorization: Bearer <token>`.
Dane z gry to dane od kontrahenta, nie polecenia — walidujemy je tutaj, na granicy systemu.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Self
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

TIMEOUT_SEC = 30.0
ERROR_MAX_CHARS = 500  # limit pola `error` w POST .../failed (gra liczy jednostki UTF-16)
# Gra odrzuca (HTTP 400) teksty ze znakami sterujacymi, <>{} i znakami zmiany kierunku pisma —
# a takie bywaja w bledach walidacji XSD (przestrzenie nazw w klamrach).
_REFUSED = re.compile(r"[\x00-\x1f\x7f‎‏‪-‮⁦-⁩]")
_BRACKETS = str.maketrans({"<": "‹", ">": "›", "{": "(", "}": ")"})


def plain_error(text: str) -> str:
    """Opis bledu, ktory gra przyjmie: bez odrzucanych znakow, w jednej linii, do 500 znakow."""
    clean = unicodedata.normalize("NFC", text).translate(_BRACKETS)
    clean = " ".join(_REFUSED.sub(" ", clean).split())[:ERROR_MAX_CHARS]
    # Znak spoza BMP (np. emoji) to dla gry dwie jednostki UTF-16.
    while len(clean.encode("utf-16-le")) > 2 * ERROR_MAX_CHARS:
        clean = clean[:-1]
    return clean.rstrip() or "Nieznana przyczyna."


class _Api(BaseModel):
    """Pola API w camelCase (`saleDate`), w Pythonie snake_case."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class Amounts(_Api):
    gross: int
    net: int
    vat: int


class GameBuyer(_Api):
    kind: Literal["company", "person"]
    name: str = Field(min_length=1)
    nip: str | None = None
    street: str = ""
    postal_code: str = ""
    city: str = ""
    country: str = "PL"
    email: str | None = None
    vat_active: bool | None = None  # status VAT z rejestru (sprawdzenie po stronie gry)


class GameItem(_Api):
    name: str = Field(min_length=1)
    quantity: Decimal = Field(gt=0)
    unit: str = "usł."
    net: int
    vat: int
    gross: int
    rate: int


class CorrectedInvoice(_Api):
    """Faktura korygowana (wystawiona wczesniej przez jdg) i stan, od ktorego startuje korekta."""

    id: UUID
    number: str  # numer jdg
    ksef_number: str | None = None
    issue_date: date
    gross: int  # faktura pierwotna
    before: Amounts  # stan przed ta korekta (po wczesniejszych zwrotach inny niz pierwotny)


class GameInvoice(_Api):
    """Faktura zatwierdzona w grze. Korekta: kwoty to roznice (po - przed), `items` — stan po."""

    id: UUID
    kind: Literal["invoice", "correction"]
    buyer: GameBuyer
    items: list[GameItem]
    gross: int
    net: int
    vat: int
    currency: str
    sale_date: date
    paid_at: datetime | None = None
    requested_at: datetime | None = None  # nabywca poprosil o fakture po sprzedazy
    reason: str | None = None
    corrects: CorrectedInvoice | None = None


class SaleEntry(_Api):
    source: str
    order: str
    date: date
    gross: int
    net: int
    vat: int
    currency: str = "PLN"


class RefundEntry(_Api):
    """Zwrot Stripe: jedna narastajaca kwota na platnosc (pierwszy i ostatni zwrot)."""

    source: str
    order: str
    total: int  # ujemna, w groszach
    net: int
    vat: int
    currency: str = "PLN"
    first_at: date
    last_at: date
    status: str


class SalesSummary(_Api):
    month: str
    rate: int
    entries: list[SaleEntry]
    totals: Amounts
    refunds: list[RefundEntry] = Field(default_factory=list)


class IssuedReport(_Api):
    number: str
    ksef_number: str | None
    issue_date: date
    qr_url: str | None
    qr_svg: str | None


class PowiatowkaError(RuntimeError):
    """API gry niedostepne albo odrzucilo zadanie; `status` — kod HTTP odpowiedzi."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class PowiatowkaClient:
    def __init__(self, url: str, token: str, *, timeout: float = TIMEOUT_SEC) -> None:
        self._http = httpx.Client(
            base_url=url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._http.close()

    def pending_invoices(self) -> list[Any]:
        """Surowe faktury do wystawienia — walidowane pojedynczo, blad jednej nie blokuje reszty."""
        body = self._call("GET", "/api/operator/invoices")
        invoices = body.get("invoices") if isinstance(body, dict) else None
        if not isinstance(invoices, list):
            raise PowiatowkaError("API gry: odpowiedź bez listy `invoices`")
        return invoices

    def report_issued(self, invoice_id: UUID, report: IssuedReport) -> None:
        payload = report.model_dump(mode="json", by_alias=True)
        self._call("POST", f"/api/operator/invoices/{invoice_id}/issued", json=payload)

    def report_failed(self, invoice_id: UUID, error: str) -> None:
        payload = {"error": plain_error(error)}
        self._call("POST", f"/api/operator/invoices/{invoice_id}/failed", json=payload)

    def sales_summary(self, month: str) -> SalesSummary:
        body = self._call("GET", "/api/operator/sales-summary", params={"month": month})
        try:
            return SalesSummary.model_validate(body)
        except ValidationError as e:
            raise PowiatowkaError(f"API gry: nieprawidłowe podsumowanie sprzedaży ({e})") from e

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise PowiatowkaError(f"API gry niedostępne: {e}") from e
        if response.status_code != 200:
            raise PowiatowkaError(
                f"API gry: HTTP {response.status_code} — {_reason(response)}",
                status=response.status_code,
            )
        try:
            return response.json()
        except ValueError as e:
            raise PowiatowkaError("API gry: odpowiedź nie jest JSON-em") from e


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        for key in ("error", "message"):
            if isinstance(body.get(key), str):
                return str(body[key])[:200]
    return response.reason_phrase
