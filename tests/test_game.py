"""Faktury z gry Powiatowka: podglad, dwufazowe wystawienie z KSeF, idempotencja, korekty."""

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import respx
from docx import Document
from lxml import etree
from typer.testing import CliRunner

from jdg_ksiegowy.app.errors import ExitCode
from jdg_ksiegowy.cli.main import cli
from jdg_ksiegowy.cli.output import STATE
from jdg_ksiegowy.ksef.client import KSeFClient, KSeFResult
from jdg_ksiegowy.ksef.qr import qr_svg
from jdg_ksiegowy.powiatowka.client import PowiatowkaClient
from jdg_ksiegowy.powiatowka.mapping import unit_price_for
from jdg_ksiegowy.registry.repository import InvoiceRepository

URL = "https://gra.example.test"
TOKEN = "token-testowy"
INVOICES = f"{URL}/api/operator/invoices"
TODAY = date.today()
runner = CliRunner()

GOLD = {"name": "Pakiet Złoty", "quantity": 1, "unit": "usł.", "net": 3984, "vat": 916,
        "gross": 4900, "rate": 23}  # fmt: skip
PAINT = {"name": "Malowanie auta", "quantity": 1, "unit": "usł.", "net": 2358, "vat": 542,
         "gross": 2900, "rate": 23}  # fmt: skip
COMPANY = {"kind": "company", "name": "Firma Testowa Sp. z o.o.", "nip": "1234563218",
           "street": "ul. Polna 1", "postalCode": "05-250", "city": "Radzymin", "country": "PL",
           "email": "firma@example.com", "source": "registry", "checkedAt": None,
           "vatActive": True}  # fmt: skip
PERSON = {"kind": "person", "name": "Jan Kowalski", "nip": None, "street": "ul. Lipowa 2",
          "postalCode": "00-001", "city": "Warszawa", "country": "PL", "email": None,
          "source": "manual", "checkedAt": None, "vatActive": None}  # fmt: skip


def sale(**over) -> dict:
    """Faktura zatwierdzona w grze (format API operatora)."""
    invoice = {
        "id": str(uuid4()),
        "kind": "invoice",
        "buyer": COMPANY,
        "items": [GOLD],
        "gross": 4900,
        "net": 3984,
        "vat": 916,
        "currency": "PLN",
        "saleDate": TODAY.isoformat(),
        "paidAt": f"{TODAY.isoformat()}T09:30:00Z",
        "requestedAt": None,
        "paymentMethod": "Stripe",
        "order": str(uuid4()),
        "reason": None,
        "approvedAt": f"{TODAY.isoformat()}T10:00:00Z",
        "corrects": None,
    }
    return {**invoice, **over}


def refund(original: dict, number: str, *, items: list, before: dict, **amounts) -> dict:
    """Korekta (zwrot) faktury `original`, wystawionej wczesniej przez jdg jako `number`."""
    stored = InvoiceRepository().get(number)
    corrects = {
        "id": original["id"],
        "number": number,
        "ksefNumber": stored.ksef_number,
        "issueDate": stored.issue_date.isoformat(),
        "items": original["items"],
        "gross": original["gross"],
        "before": before,
    }
    return sale(kind="correction", items=items, reason="Zwrot płatności", corrects=corrects,
                **amounts)  # fmt: skip


class Game:
    """Gra po HTTP (respx): faktury do wystawienia i to, co jdg do niej odeslal."""

    def __init__(self, router: respx.MockRouter):
        self.invoices: list[dict] = []
        self.issued: dict[str, dict] = {}
        self.failed: dict[str, str] = {}
        self.issued_status = 200  # odpowiedz gry na zgloszenie wystawienia
        self.requests: list[httpx.Request] = []
        self.summary: dict = {}
        base = re.escape(INVOICES)
        router.get(INVOICES).mock(side_effect=self._list)
        router.post(url__regex=rf"{base}/(?P<invoice_id>[0-9a-f-]+)/issued").mock(
            side_effect=self._issued
        )
        router.post(url__regex=rf"{base}/(?P<invoice_id>[0-9a-f-]+)/failed").mock(
            side_effect=self._failed
        )
        router.get(url__regex=rf"{re.escape(URL)}/api/operator/sales-summary\?").mock(
            side_effect=self._summary
        )

    def _list(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"invoices": self.invoices})

    def _issued(self, request: httpx.Request, invoice_id: str) -> httpx.Response:
        self.requests.append(request)
        if self.issued_status != 200:
            return httpx.Response(self.issued_status, json={"error": "odmowa gry"})
        self.issued[invoice_id] = json.loads(request.content)
        self.invoices = [i for i in self.invoices if i.get("id") != invoice_id]
        return httpx.Response(200, json={"ok": True})

    def _failed(self, request: httpx.Request, invoice_id: str) -> httpx.Response:
        self.requests.append(request)
        self.failed[invoice_id] = json.loads(request.content)["error"]
        self.invoices = [i for i in self.invoices if i.get("id") != invoice_id]
        return httpx.Response(200, json={"ok": True})

    def _summary(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={**self.summary, "month": request.url.params["month"]})

    def posts(self) -> int:
        return sum(1 for r in self.requests if r.method == "POST")


@pytest.fixture(autouse=True)
def _setup(isolated_db, monkeypatch):
    from jdg_ksiegowy.config import settings

    STATE.json = None
    monkeypatch.setattr(settings.seller, "nip", "1234567890")  # inne testy zmieniaja go trwale
    monkeypatch.setattr(settings.powiatowka, "url", URL)
    monkeypatch.setattr(settings.powiatowka, "token", TOKEN)
    monkeypatch.setattr(settings.ksef, "env", "test")
    monkeypatch.setattr(settings.ksef, "nip", "1234567890")
    monkeypatch.setattr(settings.ksef, "token", "")


@pytest.fixture
def game():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield Game(router)


def _ksef_number(n: int) -> str:
    return f"1234567890-{TODAY:%Y%m%d}-0A1B2C-3D4E5F-{n:02d}"


@pytest.fixture
def ksef(monkeypatch) -> list[str]:
    """KSeF bez sieci: kazda wysylka dostaje kolejny numer KSeF."""
    sent: list[str] = []

    def fake_send(self, xml_content, *, on_reference=None):
        sent.append(xml_content)
        return KSeFResult(
            success=True,
            env="test",
            reference_number=f"REF-{len(sent)}",
            ksef_number=_ksef_number(len(sent)),
            upo=b"<UPO/>",
        )

    monkeypatch.setattr(KSeFClient, "send_invoice", fake_send)
    return sent


def jdg(*args: str) -> tuple[int, dict]:
    result = runner.invoke(cli, list(args))
    return result.exit_code, json.loads(result.stdout)


def pending() -> dict:
    code, payload = jdg("game", "pending")
    assert code == 0, payload
    return payload["data"]


def sync_confirmed() -> dict:
    code, first = jdg("game", "sync")
    assert code == ExitCode.CONFIRMATION, first
    code, done = jdg("game", "sync", "--confirm", first["error"]["details"]["token"])
    assert code == 0, done
    return done["data"]


def _fa3(invoice) -> etree._Element:
    return etree.fromstring(Path(invoice.xml_path).read_bytes())


# --- podglad --------------------------------------------------------------------------------


def test_pending_plans_numbers_and_changes_nothing(game, ksef):
    game.invoices = [sale(), sale(buyer=PERSON)]

    data = pending()

    assert (data["count"], data["to_issue"], data["gross_to_issue"]) == (2, 2, "98.00")
    assert [i["action"] for i in data["invoices"]] == ["issue", "issue"]
    assert [i["number"] for i in data["invoices"]] == [f"A1/{TODAY:%m/%Y}", f"A2/{TODAY:%m/%Y}"]
    assert [i["buyer_nip"] for i in data["invoices"]] == ["1234563218", None]
    assert InvoiceRepository().list() == [] and ksef == [] and game.posts() == 0
    assert {r.headers["Authorization"] for r in game.requests} == {f"Bearer {TOKEN}"}


def test_invoice_requested_after_the_sale_month_is_flagged(game):
    sold = TODAY.replace(day=1) - timedelta(days=1)
    game.invoices = [
        sale(
            saleDate=sold.isoformat(), paidAt=f"{sold}T09:00:00Z", requestedAt=f"{TODAY}T08:00:00Z"
        )
    ]

    (invoice,) = pending()["invoices"]

    assert invoice["requested_at"] == TODAY.isoformat()
    assert any(f"--month {sold:%Y-%m}" in w for w in invoice["warnings"])


# --- wystawienie ----------------------------------------------------------------------------


def test_sync_is_two_phase_and_issues_company_and_person_invoices(game, ksef):
    company, person = sale(), sale(buyer=PERSON)
    game.invoices = [company, person]

    code, first = jdg("game", "sync")

    assert code == ExitCode.CONFIRMATION
    summary = first["error"]["details"]["summary"]
    assert len(summary["do_wystawienia"]) == 2 and summary["brutto_do_wystawienia"] == "98.00"
    assert summary["env"] == "test" and "uwaga" in summary
    assert ksef == [] and game.posts() == 0 and InvoiceRepository().list() == []

    code, done = jdg("game", "sync", "--confirm", first["error"]["details"]["token"])

    assert code == 0, done
    assert done["data"]["issued"] == 2 and len(ksef) == 2
    repo = InvoiceRepository()
    for game_invoice, item in zip((company, person), done["data"]["invoices"], strict=True):
        invoice = repo.find_external(f"powiatowka:{game_invoice['id']}")
        assert invoice.number == item["number"] and invoice.ksef_number == item["ksef_number"]
        assert (invoice.payment_method, invoice.paid_at.date()) == ("card", TODAY)
        assert (invoice.total_net, invoice.total_vat, invoice.total_gross) == (
            Decimal("39.84"), Decimal("9.16"), Decimal("49.00"),
        )  # fmt: skip
        root = _fa3(invoice)
        assert root.findtext(".//{*}FormaPlatnosci") == "2"  # karta
        assert root.findtext(".//{*}Zaplacono") == "1"
        assert root.findtext(".//{*}DataZaplaty") == TODAY.isoformat()
        assert root.findtext(".//{*}P_15") == "49.00"
        report = game.issued[game_invoice["id"]]
        assert (report["number"], report["ksefNumber"]) == (invoice.number, invoice.ksef_number)
        assert report["issueDate"] == TODAY.isoformat()
        assert report["qrUrl"].startswith(
            f"https://qr-test.ksef.mf.gov.pl/invoice/1234567890/{TODAY:%d-%m-%Y}/"
        )
        assert report["qrSvg"].startswith("<svg ")
    company_xml, person_xml = (
        _fa3(repo.find_external(f"powiatowka:{g['id']}")) for g in (company, person)
    )
    assert company_xml.findtext(".//{*}Podmiot2//{*}NIP") == "1234563218"
    assert person_xml.find(".//{*}Podmiot2//{*}BrakID") is not None
    assert {r.headers["Authorization"] for r in game.requests} == {f"Bearer {TOKEN}"}


def test_rerun_after_failed_report_does_not_issue_again(game, ksef):
    invoice = sale()
    game.invoices = [invoice]
    game.issued_status = 500

    first = sync_confirmed()

    assert first["invoices"][0]["outcome"] == "error"
    number = first["invoices"][0]["number"]
    assert number and InvoiceRepository().get(number).ksef_number == _ksef_number(1)

    game.issued_status = 200
    plan = pending()["invoices"]
    assert [(i["action"], i["number"]) for i in plan] == [("report", number)]

    second = sync_confirmed()

    assert [(i["outcome"], i["number"]) for i in second["invoices"]] == [("reported", number)]
    assert len(ksef) == 1 and len(InvoiceRepository().list()) == 1
    assert game.issued[invoice["id"]]["number"] == number


def test_store_without_ksef_send_is_resumed_not_reissued(game, ksef, monkeypatch):
    """Przerwany przebieg (faktura w rejestrze, bez wysylki do KSeF) — kolejny ja dosyla."""
    from jdg_ksiegowy.app import ksef as ksef_app
    from jdg_ksiegowy.app.errors import ExternalServiceError

    def broken(approved, client, *, content):
        raise ExternalServiceError("KSeF niedostępny")

    invoice = sale()
    game.invoices = [invoice]
    with monkeypatch.context() as patch:
        patch.setattr(ksef_app, "send_approved", broken)
        first = sync_confirmed()
    assert first["invoices"][0]["outcome"] == "error" and game.posts() == 0

    assert [i["action"] for i in pending()["invoices"]] == ["send"]
    second = sync_confirmed()

    assert second["invoices"][0]["outcome"] == "issued" and len(ksef) == 1
    assert len(InvoiceRepository().list()) == 1


def test_unrepresentable_gross_is_reported_as_failed(game, ksef):
    invoice = sale(items=[{**GOLD, "net": 73089, "vat": 16811, "gross": 89900}],
                   gross=89900, net=73089, vat=16811)  # fmt: skip
    game.invoices = [invoice]

    (planned,) = pending()["invoices"]
    assert planned["action"] == "fail" and "art. 106e ust. 7–8" in planned["problem"]

    done = sync_confirmed()

    assert done["failed"] == 1 and "899,00" in game.failed[invoice["id"]]
    assert "art. 106e ust. 7–8" in game.failed[invoice["id"]]
    assert InvoiceRepository().list() == [] and ksef == []


def test_split_other_than_the_games_pdf_is_failed(game, ksef):
    """Gra dzieli brutto calosci (63,41 + 14,59), jdg kazda pozycje (63,42 + 14,58): PDF z gry
    pokazalby inne kwoty niz faktura w KSeF, wiec jdg jej nie wystawia."""
    invoice = sale(items=[GOLD, PAINT], gross=7800, net=6341, vat=1459)
    game.invoices = [invoice]

    done = sync_confirmed()

    reason = game.failed[invoice["id"]]
    assert done["failed"] == 1 and "63,42/14,58" in reason and "63,41/14,59" in reason
    assert InvoiceRepository().list() == [] and ksef == []


def test_foreign_currency_and_buyer_are_failed_with_reason(game, ksef):
    eur, foreign = sale(currency="EUR"), sale(buyer={**COMPANY, "country": "DE", "nip": None})
    game.invoices = [eur, foreign]

    sync_confirmed()

    assert "EUR" in game.failed[eur["id"]] and "DE" in game.failed[foreign["id"]]
    assert InvoiceRepository().list() == []


def test_failed_reason_has_no_characters_the_game_refuses(game):
    """Gra odrzuca w opisie bledu <>{} i znaki sterujace (HTTP 400) — np. z bledu XSD."""
    invoice_id = uuid4()
    xsd = "Element '{http://crd.gov.pl/wzor/2025/06/25/13775/}P_3A':\n\twartość <za długa>\x07"

    with PowiatowkaClient(URL, TOKEN) as api:
        api.report_failed(invoice_id, xsd + " 🚗" * 300)  # emoji: dwie jednostki UTF-16

    sent = game.failed[str(invoice_id)]
    assert sent.startswith("Element '(http://crd.gov.pl/wzor/2025/06/25/13775/)P_3A': wartość")
    assert "‹za długa›" in sent and not re.search(r"[<>{}\x00-\x1f\x7f]", sent)
    assert len(sent.encode("utf-16-le")) <= 1000 and sent == sent.strip()


# --- KSeF bez numeru, konflikt z gra, token partii ------------------------------------------


def test_ksef_without_number_waits_and_is_reported_after_backfill(game, monkeypatch):
    sent: list[str] = []

    def accepted_without_number(self, xml_content, *, on_reference=None):
        sent.append(xml_content)
        return KSeFResult(success=False, env="test", reference_number="REF-1", error="timeout")

    monkeypatch.setattr(KSeFClient, "send_invoice", accepted_without_number)
    invoice = sale()
    game.invoices = [invoice]

    first = sync_confirmed()

    (item,) = first["invoices"]
    assert item["outcome"] == "waiting" and "backfill" in item["message"]
    assert game.posts() == 0 and len(sent) == 1

    code, nothing = jdg("game", "sync")  # tylko czekajace: bez tokena, bez wysylek
    assert code == 0 and nothing["data"]["waiting"] == 1 and len(sent) == 1

    InvoiceRepository().set_ksef_number(item["number"], _ksef_number(7), None)  # backfill
    second = sync_confirmed()

    assert second["invoices"][0]["outcome"] == "reported" and len(sent) == 1
    assert game.issued[invoice["id"]]["ksefNumber"] == _ksef_number(7)


def test_conflict_on_report_is_shown_and_not_retried(game, ksef):
    from jdg_ksiegowy.app.audit import logged

    game.invoices = [sale()]
    game.issued_status = 409

    first = sync_confirmed()

    (item,) = first["invoices"]
    assert item["outcome"] == "conflict" and "ręcznie" in item["message"]
    assert logged("game.conflict", item["number"])
    posts = game.posts()

    assert [i["action"] for i in pending()["invoices"]] == ["conflict"]
    code, again = jdg("game", "sync")  # nic do wyslania: bez tokena i bez ponowienia
    assert code == 0 and again["data"]["conflicts"] == 1
    assert game.posts() == posts and len(ksef) == 1


def test_token_covers_the_batch(game, ksef):
    game.invoices = [sale()]
    _, first = jdg("game", "sync")
    game.invoices.append(sale(buyer=PERSON))  # operator zatwierdzil kolejna fakture

    code, stale = jdg("game", "sync", "--confirm", first["error"]["details"]["token"])

    assert code == ExitCode.CONFIRMATION and "nieaktualny" in stale["error"]["message"]
    assert len(stale["error"]["details"]["summary"]["do_wystawienia"]) == 2
    assert ksef == [] and game.posts() == 0 and InvoiceRepository().list() == []


def test_sync_over_mcp_is_two_phase(game, ksef):
    from jdg_ksiegowy.cli import mcp_server

    game.invoices = [sale()]
    tools = mcp_server.tool_defs()

    first = mcp_server.call(tools, "game_sync", {})
    assert first["error"]["code"] == "CONFIRMATION_REQUIRED" and ksef == []

    done = mcp_server.call(tools, "game_sync", {"confirm": first["error"]["details"]["token"]})
    assert done["ok"] and done["data"]["issued"] == 1 and len(ksef) == 1


# --- korekty --------------------------------------------------------------------------------


def test_full_refund_is_issued_as_correction_of_the_game_invoice(game, ksef):
    original = sale()
    game.invoices = [original]
    number = sync_confirmed()["invoices"][0]["number"]
    first = InvoiceRepository().get(number)

    correction = refund(original, number, items=[], before={"gross": 4900, "net": 3984, "vat": 916},
                        gross=-4900, net=-3984, vat=-916)  # fmt: skip
    game.invoices = [correction]
    done = sync_confirmed()

    (item,) = done["invoices"]
    assert (item["outcome"], item["number"]) == ("issued", f"KOR1/{TODAY:%m/%Y}")
    kor = InvoiceRepository().get(item["number"])
    assert (kor.corrected_number, kor.corrected_ksef_number) == (number, first.ksef_number)
    assert (kor.total_net, kor.total_vat, kor.total_gross) == (
        Decimal("-39.84"), Decimal("-9.16"), Decimal("-49.00"),
    )  # fmt: skip
    assert kor.external_id == f"powiatowka:{correction['id']}" and kor.payment_method == "card"
    root = _fa3(kor)
    assert root.findtext(".//{*}RodzajFaktury") == "KOR"
    assert root.findtext(".//{*}NrKSeFFaKorygowanej") == first.ksef_number
    assert game.issued[correction["id"]]["number"] == item["number"]


def test_partial_refund_with_a_different_vat_split_is_failed(game, ksef):
    """Kontrakt gry: roznice netto/VAT korekty musza wyjsc w jdg dokladnie takie jak w grze."""
    original = sale(items=[GOLD, PAINT], gross=7800, net=6342, vat=1458)
    game.invoices = [original]
    number = sync_confirmed()["invoices"][0]["number"]

    # Gra dzieli kazdy stan na netto/VAT od brutto calosci: 78,00 -> 63,41 + 14,59
    correction = refund(original, number, items=[GOLD], before={"gross": 7800, "net": 6341,
                        "vat": 1459}, gross=-2900, net=-2357, vat=-543)  # fmt: skip
    game.invoices = [correction]
    done = sync_confirmed()

    assert done["invoices"][0]["outcome"] == "failed"
    reason = game.failed[correction["id"]]
    assert "-23,58" in reason and "-23,57" in reason and "art. 106e" in reason
    assert InvoiceRepository().corrections_of(number) == []


def test_refund_of_an_invoice_jdg_does_not_know_is_failed(game, ksef):
    unknown = sale()
    correction = sale(kind="correction", items=[], gross=-4900, net=-3984, vat=-916,
                      corrects={"id": unknown["id"], "number": "A9/01/2026", "ksefNumber": None,
                                "issueDate": "2026-01-05", "gross": 4900,
                                "before": {"gross": 4900, "net": 3984, "vat": 916}})  # fmt: skip
    game.invoices = [correction]

    (planned,) = pending()["invoices"]

    assert planned["action"] == "fail" and "A9/01/2026" in planned["problem"]


# --- zestawienie sprzedazy bez faktur ---------------------------------------------------------


def test_summary_lists_sales_and_refunds_separately(game):
    game.summary = {
        "rate": 23,
        "entries": [
            {"type": "sale", "source": "purchase", "order": "o-1", "date": "2026-10-03",
             "gross": 4900, "net": 3984, "vat": 916, "currency": "PLN"},
            {"type": "sale", "source": "paint", "order": "o-2", "date": "2026-10-09",
             "gross": 2900, "net": 2358, "vat": 542, "currency": "PLN"},
        ],
        "totals": {"gross": 7800, "net": 6342, "vat": 1458},
        "refunds": [
            {"source": "purchase", "order": "o-0", "total": -4900, "net": -3984, "vat": -916,
             "currency": "PLN", "firstAt": "2026-10-05", "lastAt": "2026-10-07",
             "status": "succeeded"},
        ],
    }  # fmt: skip

    code, payload = jdg("game", "summary", "--month", "2026-10")

    assert code == 0, payload
    data = payload["data"]
    assert (data["month"], data["count"], data["gross"], data["vat"]) == (
        "2026-10",
        2,
        "78.00",
        "14.58",
    )
    assert [r["total"] for r in data["refunds"]] == ["-49.00"] and data["refunds_gross"] == "-49.00"
    assert "JPK_V7M" in data["note"]
    assert game.requests[-1].url.params["month"] == "2026-10"


def test_summary_rejects_malformed_month():
    result = runner.invoke(cli, ["game", "summary", "--month", "2026-13"])
    assert result.exit_code == ExitCode.USAGE


# --- konfiguracja i API ---------------------------------------------------------------------


def test_missing_or_plain_http_config_is_a_config_error(monkeypatch):
    from jdg_ksiegowy.config import settings

    monkeypatch.setattr(settings.powiatowka, "token", "")
    code, payload = jdg("game", "pending")
    assert code == ExitCode.CONFIG and "POWIATOWKA_TOKEN" in payload["error"]["hint"]

    monkeypatch.setattr(settings.powiatowka, "token", TOKEN)
    monkeypatch.setattr(settings.powiatowka, "url", "http://gra.example.test")
    code, payload = jdg("game", "pending")
    assert code == ExitCode.CONFIG and "https" in payload["error"]["message"]


def test_rejected_token_points_at_the_config():
    with respx.mock(assert_all_mocked=True) as router:
        router.get(INVOICES).mock(return_value=httpx.Response(401, json={"error": "zły token"}))
        code, payload = jdg("game", "pending")
    assert code == ExitCode.CONFIG and "POWIATOWKA_TOKEN" in payload["error"]["hint"]


# --- kwoty, QR, wizualizacja ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("gross", "quantity", "price"),
    [
        ("49.00", "1", "39.84"),
        ("-49.00", "1", "-39.84"),
        ("29.00", "1", "23.58"),
        ("899.00", "1", None),  # VAT od netto nie trafia w te kwote brutto
        ("98.00", "1", None),
        ("98.01", "2", "39.84"),
    ],
)
def test_unit_price_reproduces_the_gross(gross, quantity, price):
    found = unit_price_for(Decimal(gross), Decimal("23"), Decimal(quantity))
    assert found == (None if price is None else Decimal(price))


def test_qr_svg_is_a_scalable_svg_element():
    svg = qr_svg("https://qr-test.ksef.mf.gov.pl/invoice/1234567890/20-11-2026/abc")
    assert svg.startswith('<svg width="') and 'viewBox="0 0 ' in svg
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg and "<?xml" not in svg


def test_card_invoice_visualization_shows_payment_not_due_date(game, ksef):
    game.invoices = [sale()]
    number = sync_confirmed()["invoices"][0]["number"]
    invoice = InvoiceRepository().get(number)

    text = "\n".join(p.text for p in Document(invoice.docx_path).paragraphs)

    assert f"Data zapłaty: {TODAY:%d.%m.%Y}" in text and "Zapłacono kartą: 49,00" in text
    assert "Termin płatności" not in text and "Nr konta" not in text
    assert f"Numer KSeF: {invoice.ksef_number}" in text
