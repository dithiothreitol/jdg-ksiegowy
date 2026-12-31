"""Uruchamiany jawnie test klienta JDG z kodem serwera gry. Zobacz docs/powiatowka.md."""

import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from jdg_ksiegowy.app import game as app
from jdg_ksiegowy.config import settings
from tests import test_game
from tests.test_game import GOLD, TODAY, URL, refund, sale, sync_confirmed

_setup = test_game._setup
ksef = test_game.ksef


@pytest.fixture
def provider(respx_mock, monkeypatch):
    repo = Path(os.environ.get("POWIATOWKA_REPO", "../powiatowka")).resolve()
    loader = repo / "node_modules/tsx/dist/loader.mjs"
    assert loader.is_file(), f"Brak tsx w {repo}. Sprawdź POWIATOWKA_REPO i zależności gry."
    monkeypatch.setattr(settings.powiatowka, "token", "x" * 40)
    script = Path(__file__).with_name("powiatowka_provider.mjs")
    env = {
        k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP", "HOME") if k in os.environ
    }
    env["TSX_DISABLE_CACHE"] = "1"
    with subprocess.Popen(
        ["node", "--import", loader.as_uri(), str(script), str(repo)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        env=env,
    ) as process:
        state = {"rows": [], "originals": [], "responses": []}

        def handle(request):
            path = request.url.path
            row = state["rows"][0] if state["rows"] else None
            if path.endswith("/invoices"):
                reads = [state["rows"], state["originals"]]
            elif path.endswith("/issued"):
                row = state.get("stored", row)
                assert path.endswith(f"/{row['id']}/issued")
                reads = [[row]]
                if row["status"] == "approved":
                    reads.append(state.get("taken", []))
            elif path.endswith("/failed"):
                assert path.endswith(f"/{row['id']}/failed")
                reads = []
            else:
                assert path.endswith("/sales-summary")
                reads = state["summary"]
            options = {"method": request.method, "headers": dict(request.headers)}
            if request.content:
                options["body"] = request.content.decode()
            payload = {
                "path": request.url.raw_path.decode(),
                "options": options,
                "reads": reads,
                "returned": state.get("returned", [row]),
            }
            process.stdin.write(json.dumps(payload) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            assert line, f"Proces Node zakończył pracę (kod {process.poll()})"
            reply = json.loads(line)
            assert reply["unused"] == 0, reply
            state["responses"].append(reply)
            if path.endswith("/issued") and state.pop("drop_response", False):
                raise httpx.ReadTimeout("Symulowana utrata odpowiedzi", request=request)
            return httpx.Response(reply["status"], content=reply["body"].encode())

        respx_mock.route(url__startswith=URL).mock(side_effect=handle)
        try:
            yield state
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                raise


def test_operator_routes(provider, ksef):
    original = sale(status="approved")
    provider["rows"] = [original]
    result = sync_confirmed()
    assert result["issued"] == 1, result
    number = result["invoices"][0]["number"]
    response = provider["responses"][-1]
    assert json.loads(response["body"]) == {"ok": True}
    assert response["qr"]["key"] == f"invoices/{original['id']}.qr.svg"
    assert response["qr"]["size"] > 0
    issued = response["changes"][0]
    assert (
        issued["number"] == number and issued["ksefNumber"] == result["invoices"][0]["ksef_number"]
    )
    assert issued["qrUrl"].startswith("https://")

    correction = refund(
        original,
        number,
        items=[{**GOLD, "gross": 0, "net": 0, "vat": 0}],
        before={"gross": 4900, "net": 3984, "vat": 916},
        gross=-4900,
        net=-3984,
        vat=-916,
        refundTotal=4900,
        correctsId=original["id"],
        status="approved",
    )
    provider["rows"] = [correction]
    provider["originals"] = [{**original, **issued}]
    result = sync_confirmed()
    assert result["issued"] == 1 and result["invoices"][0]["number"].startswith("KOR")
    assert len(ksef) == 2

    provider["originals"] = []
    provider["rows"] = [sale(currency="EUR", status="approved")]
    assert sync_confirmed()["failed"] == 1
    assert provider["responses"][-1]["changes"][0]["status"] == "failed"
    provider["returned"] = []
    assert sync_confirmed()["conflicts"] == 1
    assert json.loads(provider["responses"][-1]["body"]) == {"error": "invoice_conflict"}

    provider["rows"] = [sale(status="approved")]
    provider["taken"] = [{"id": original["id"]}]
    result = sync_confirmed()
    assert result["conflicts"] == 1 and "do innego dokumentu" in result["invoices"][0]["message"]
    assert json.loads(provider["responses"][-1]["body"]) == {"error": "invoice_number"}
    assert app.sync().conflicts == 1 and len(ksef) == 3

    at = original["paidAt"]
    order = {"id": original["order"], "amount": 4900, "currency": "PLN", "at": at}
    issue = {
        "purchaseId": order["id"],
        "amount": 4900,
        "currency": "PLN",
        "status": "resolved",
        "createdAt": at,
        "updatedAt": at,
    }
    provider["summary"] = [[], [order], [], [], [{"issue": issue, "kind": "primary"}]]
    summary = app.sales_summary(TODAY.strftime("%Y-%m"))
    assert summary.gross == 49 and summary.refunds_gross == -49


def test_provider_replay_after_lost_response(provider, ksef):
    original = sale(status="approved")
    provider["rows"] = [original]
    provider["drop_response"] = True
    result = sync_confirmed()
    assert result["errors"] == 1 and len(ksef) == 1
    first = provider["responses"][-1]
    assert first["status"] == 200 and first["qr"]
    # Symulacja starego odczytu kolejki, gdy w chwili POST dokument jest już wystawiony.
    provider["stored"] = {**original, **first["changes"][0]}
    assert app.pending().invoices[0].warnings
    assert sync_confirmed()["reported"] == 1 and len(ksef) == 1
    replay = provider["responses"][-1]
    assert replay["status"] == 200 and replay["changes"] == [] and replay["qr"] is None
    # Ten sam identyfikator z innym numerem nie spełnia warunku bezpiecznego powtórzenia.
    provider["stored"]["number"] = "A99/12/2026"
    result = sync_confirmed()
    assert result["conflicts"] == 1 and "Stan faktury" in result["invoices"][0]["message"]
    assert len(ksef) == 1
