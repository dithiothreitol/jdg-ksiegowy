"""Próby kontraktu API gry. Atrapy HTTP i KSeF, wyłącznie dane syntetyczne."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest
from pydantic import ValidationError

from jdg_ksiegowy.app import game as app
from jdg_ksiegowy.app.audit import audit, start_attempt
from jdg_ksiegowy.app.errors import ConfirmationRequiredError
from jdg_ksiegowy.config import PowiatowkaConfig, settings
from jdg_ksiegowy.powiatowka.client import PowiatowkaClient
from jdg_ksiegowy.powiatowka.contract import PowiatowkaError, ReportContract, ReportStatus
from jdg_ksiegowy.registry.repository import InvoiceRepository
from tests import test_game
from tests.test_game import INVOICES, TOKEN, URL, sale, sync_confirmed

_setup = test_game._setup
ksef = test_game.ksef
game = test_game.game


def _mock_report(router, kind, reply):
    raw = sale(currency="EUR" if kind == "failed" else "PLN")
    router.get(INVOICES).respond(200, json={"invoices": [raw]})
    return router.post(f"{INVOICES}/{raw['id']}/{kind}").mock(return_value=reply)


@pytest.mark.parametrize("kind", ["issued", "failed"])
@pytest.mark.parametrize("enabled", [True, False])
def test_204_is_opt_in_for_each_endpoint(respx_mock, ksef, monkeypatch, kind, enabled):
    other = "failed" if kind == "issued" else "issued"
    flag = kind if enabled else other
    monkeypatch.setattr(settings.powiatowka, f"{flag}_ack", "json_or_204")
    post = _mock_report(respx_mock, kind, httpx.Response(204))
    result = sync_confirmed()
    assert result[kind] == int(enabled) and result["errors"] == int(not enabled)
    assert post.call_count == 1 and len(ksef) == int(kind == "issued")
    if not enabled:
        assert "HTTP 204" in result["invoices"][0]["message"]


@pytest.mark.parametrize("kind", ["issued", "failed"])
def test_202_is_not_a_final_ack_and_old_token_cannot_repeat_post(respx_mock, ksef, kind):
    post = _mock_report(respx_mock, kind, httpx.Response(202, json={"queued": True}))
    with pytest.raises(ConfirmationRequiredError) as approval:
        app.sync()
    result = app.sync(confirm=approval.value.token)
    assert result.waiting == 1 and result.errors == result.failed == result.issued == 0
    assert "HTTP 202" in result.invoices[0].message and "backfill" not in result.note
    assert app.pending().invoices[0].warnings
    with pytest.raises(ConfirmationRequiredError) as retry:
        app.sync(confirm=approval.value.token)
    assert retry.value.token != approval.value.token and post.call_count == 1
    assert "Ponowienie zgłoszenia" in str(retry.value.summary)
    post.respond(200, json={"ok": True})
    done = app.sync(confirm=retry.value.token)
    assert done.reported + done.failed == 1 and post.call_count == 2
    assert len(ksef) == int(kind == "issued")


def test_read_timeout_requires_new_consent_without_sending_to_ksef_again(respx_mock, ksef):
    raw = sale()
    respx_mock.get(INVOICES).respond(200, json={"invoices": [raw]})
    post = respx_mock.post(f"{INVOICES}/{raw['id']}/issued").mock(
        side_effect=httpx.ReadTimeout("timeout")
    )
    assert sync_confirmed()["errors"] == 1
    with pytest.raises(ConfirmationRequiredError) as retry:
        app.sync()
    assert "Ponowienie zgłoszenia" in str(retry.value.summary)
    assert app.sync(confirm=retry.value.token).errors == 1
    with pytest.raises(ConfirmationRequiredError):
        app.sync(confirm=retry.value.token)
    assert post.call_count == 2 and len(ksef) == 1


@pytest.mark.parametrize("path", ["invoices", "sales-summary"])
@pytest.mark.parametrize("status", [202, 204])
def test_read_always_needs_200_json(respx_mock, status, path):
    respx_mock.get(f"{URL}/api/operator/{path}").respond(status)
    contract = ReportContract(issued="json_or_204", failed="json_or_204")
    with PowiatowkaClient(URL, TOKEN, contract=contract) as api:
        with pytest.raises(PowiatowkaError) as error:
            if path == "invoices":
                api.pending_invoices()
            else:
                api.sales_summary("2026-01")
    assert error.value.status == status


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"bad",
        b"[]",
        b"{}",
        b'{"ok":false}',
        b'{"error":"x"}',
        b'{"success":false}',
        b'{"queued":true}',
        b'{"ok":1}',
        b'{"ok":true,"error":"x"}',
    ],
)
def test_unsuccessful_200_is_not_confirmed(body):
    with pytest.raises(PowiatowkaError):
        ReportContract().interpret("issued", httpx.Response(200, content=body))


@pytest.mark.parametrize("kind", ["issued", "failed"])
def test_ambiguous_json_does_not_finish_report(respx_mock, ksef, kind):
    post = _mock_report(respx_mock, kind, httpx.Response(200, json={"success": False}))
    result = sync_confirmed()
    assert result["issued"] == result["reported"] == result["failed"] == 0
    assert result["errors"] == 1 and post.call_count == 1
    assert "brak potwierdzenia" in result["invoices"][0]["message"]
    assert app.pending().invoices[0].warnings


def test_ack_modes_do_not_change_http_errors_or_positive_json():
    for contract in (ReportContract(), ReportContract("json_or_204", "json_or_204")):
        for kind in ("issued", "failed"):
            ok = httpx.Response(200, json={"ok": True})
            assert contract.interpret(kind, ok) == ReportStatus.CONFIRMED
            for status in (201, 401, 403, 409, 429, 500):
                with pytest.raises(PowiatowkaError) as error:
                    contract.interpret(kind, httpx.Response(status, json={"ok": True}))
                assert error.value.status == status


def test_contract_change_invalidates_approval_but_preserves_the_plan(game, ksef, monkeypatch):
    game.invoices = [sale()]
    with pytest.raises(ConfirmationRequiredError) as first:
        app.sync()
    monkeypatch.setattr(settings.powiatowka, "issued_ack", "json_or_204")
    with pytest.raises(ConfirmationRequiredError) as second:
        app.sync(confirm=first.value.token)
    assert second.value.summary["potwierdzenia"]["issued"] == "json_or_204"
    assert first.value.summary["do_wystawienia"] == second.value.summary["do_wystawienia"]
    assert not ksef and not game.posts() and not InvoiceRepository().list()


def test_unknown_contract_fails_validation():
    with pytest.raises(ValidationError):
        PowiatowkaConfig(issued_ack="any")


def test_only_one_worker_may_start_the_same_report():
    InvoiceRepository()  # inicjalizacja bazy przed wątkami
    barrier = Barrier(2, timeout=15)

    def start():
        barrier.wait()
        return start_attempt("game.post.issued", "test", None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(start) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [False, True]


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("invoice_number", "do innego dokumentu"),
        ("invoice_conflict", "Stan faktury"),
        ("unknown", "HTTP 409"),
    ],
)
def test_issued_conflict_reason_survives_reload(respx_mock, ksef, code, reason):
    post = _mock_report(respx_mock, "issued", httpx.Response(409, json={"error": code}))
    item = sync_confirmed()["invoices"][0]
    assert item["outcome"] == "conflict" and reason in item["message"]
    assert app.pending().invoices[0].problem == item["message"]
    assert app.sync().conflicts == 1 and post.call_count == len(ksef) == 1
    # Stare wpisy bez kodu błędu muszą nadal blokować powtórzenie.
    audit("game.conflict", item["number"], "refused", {"error": "old"})
    assert "HTTP 409" in app.pending().invoices[0].problem
    assert app.sync().conflicts == 1 and post.call_count == 1


def test_failed_conflict_allows_corrected_sale_after_new_approval(respx_mock, ksef):
    raw = sale(currency="EUR")
    queue = respx_mock.get(INVOICES).respond(200, json={"invoices": [raw]})
    failed = respx_mock.post(f"{INVOICES}/{raw['id']}/failed").respond(
        409, json={"error": "invoice_conflict"}
    )
    result = sync_confirmed()
    assert result["conflicts"] == 1 and result["errors"] == result["failed"] == 0
    assert "HTTP 409" in result["invoices"][0]["message"]
    assert not ksef and app.pending().invoices[0].warnings
    queue.respond(200, json={"invoices": [{**raw, "currency": "PLN"}]})
    issued = respx_mock.post(f"{INVOICES}/{raw['id']}/issued").respond(200, json={"ok": True})
    assert sync_confirmed()["issued"] == 1
    assert failed.call_count == issued.call_count == len(ksef) == 1


def test_empty_queue_does_not_claim_all_invoices_were_processed(game, ksef):
    preview = app.pending()
    assert preview.count == 0 and not ksef and not game.posts()
    assert "czas pobrania" in preview.note and "100" in preview.note
