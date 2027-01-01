"""Bezpieczenstwo czynnosci nieodwracalnych: bez waznego tokena zero wywolan na zewnatrz."""

import base64
import json
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from typer.testing import CliRunner

from jdg_ksiegowy.app.errors import ExitCode
from jdg_ksiegowy.cli.main import cli
from jdg_ksiegowy.cli.output import STATE
from jdg_ksiegowy.ksef.client import KSeFClient, KSeFResult
from jdg_ksiegowy.ksef.qr import qr_png, verification_url
from jdg_ksiegowy.registry.repository import FilingRepository, InvoiceRepository

runner = CliRunner()
MF = "https://test-e-dokumenty.mf.gov.pl"
BLOB = "https://blob.example.test/REF1/B1?sas=x"
KSEF_NUMBER = "1234567890-20261110-0A1B2C-3D4E5F-6A"


def jdg(*args: str) -> tuple[int, dict]:
    result = runner.invoke(cli, list(args))
    return result.exit_code, json.loads(result.stdout)


@pytest.fixture(autouse=True)
def _setup(isolated_db, monkeypatch):
    from jdg_ksiegowy.config import settings

    STATE.json = None
    monkeypatch.setattr(settings.ksef, "env", "test")
    monkeypatch.setattr(settings.ksef, "nip", "1234567890")
    monkeypatch.setattr(settings.mf, "env", "test")
    monkeypatch.setattr(settings.mf, "pesel", "44051401458")
    monkeypatch.setattr(settings.mf, "cert_path", None)
    monkeypatch.setattr(settings.mf, "cert_url", None)


@pytest.fixture
def no_network():
    """Kazde nieoczekiwane zadanie HTTP konczy test bledem."""
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router


@pytest.fixture
def sent(monkeypatch) -> list[str]:
    calls: list[str] = []

    def fake_send(self, xml_content, *, on_reference=None):
        calls.append(xml_content)
        return KSeFResult(
            success=True,
            env="test",
            reference_number="20261110-EE-REF",
            ksef_number=KSEF_NUMBER,
            upo=b"<UPO/>",
        )

    monkeypatch.setattr(KSeFClient, "send_invoice", fake_send)
    return calls


def _issue() -> str:
    code, payload = jdg(
        "invoice",
        "issue",
        "--buyer-nip",
        "5260250274",
        "--buyer-name",
        "Klient",
        "--buyer-address",
        "ul. X 1, 00-001 Warszawa",
        "--net",
        "1000",
        "--description",
        "Usluga",
        "--issue-date",
        "2026-11-10",
    )
    assert code == 0, payload
    return payload["data"]["number"]


def _audit_outcomes(action: str) -> list[str]:
    from jdg_ksiegowy.app.audit import recent

    return [r.outcome for r in reversed(recent()) if r.action == action]


# --- KSeF ----------------------------------------------------------------------------


def test_ksef_send_requires_token_and_sends_nothing(sent, no_network):
    number = _issue()
    code, payload = jdg("ksef", "send", number)

    assert code == ExitCode.CONFIRMATION
    err = payload["error"]
    assert err["code"] == "CONFIRMATION_REQUIRED"
    assert err["details"]["summary"]["env"] == "test"
    assert err["details"]["summary"]["brutto"] == "1230.00"
    assert sent == [] and no_network.calls.call_count == 0


def test_ksef_send_wrong_token_is_refused(sent):
    number = _issue()
    code, payload = jdg("ksef", "send", number, "--confirm", "deadbeef0000")
    assert code == ExitCode.CONFIRMATION
    assert "nieaktualny" in payload["error"]["message"]
    assert sent == []
    assert _audit_outcomes("ksef.send") == ["refused"]


def test_ksef_send_with_token_sends_once_and_records(sent):
    number = _issue()
    _, prepared = jdg("ksef", "send", number)
    token = prepared["error"]["details"]["token"]

    code, payload = jdg("ksef", "send", number, "--confirm", token)

    assert code == 0, payload
    assert payload["data"]["ksef_number"] == KSEF_NUMBER
    assert Path(payload["data"]["upo_path"]).read_bytes() == b"<UPO/>"
    assert len(sent) == 1
    assert _audit_outcomes("ksef.send") == ["pending", "ok"]

    code, payload = jdg("ksef", "send", number, "--confirm", token)  # ponowna wysylka
    assert code == ExitCode.DOMAIN and payload["error"]["code"] == "CONFLICT"
    assert len(sent) == 1


def test_token_bound_to_file_content(sent):
    """Zmiana pliku blokuje wysyłkę nawet po ponownym wywołaniu bez tokena."""
    number = _issue()
    _, prepared = jdg("ksef", "send", number)
    token = prepared["error"]["details"]["token"]
    _, shown = jdg("invoice", "show", number)
    xml = Path(shown["data"]["xml_path"])
    xml.write_text(xml.read_text(encoding="utf-8").replace("Usluga", "Inna usluga"), "utf-8")

    for args in [("--confirm", token), ()]:
        code, result = jdg("ksef", "send", number, *args)
        assert code == ExitCode.DOMAIN and result["error"]["code"] == "CONFLICT"
    assert sent == []


def test_token_bound_to_environment(sent, monkeypatch):
    """Token wydany dla srodowiska test nie zadziala po przelaczeniu na prod."""
    from jdg_ksiegowy.config import settings

    number = _issue()
    _, prepared = jdg("ksef", "send", number)
    monkeypatch.setattr(settings.ksef, "env", "prod")
    monkeypatch.setattr(settings.ksef, "token", "x")

    code, payload = jdg("ksef", "send", number, "--confirm", prepared["error"]["details"]["token"])
    assert code == ExitCode.CONFIRMATION
    assert payload["error"]["details"]["summary"]["env"] == "prod"
    assert sent == []


# --- bramka MF ------------------------------------------------------------------------


def _build_jpk() -> Path:
    _issue_october()
    code, payload = jdg("jpk", "build", "--year", "2026", "--month", "10")
    assert code == 0 and payload["data"]["xsd_valid"], payload
    return Path(payload["data"]["file_path"])


def _issue_october() -> None:
    jdg(
        "invoice",
        "issue",
        "--buyer-nip",
        "5260250274",
        "--buyer-name",
        "Klient",
        "--buyer-address",
        "ul. X 1, 00-001 Warszawa",
        "--net",
        "500",
        "--description",
        "Usluga",
        "--issue-date",
        "2026-10-20",
    )


def _mock_gateway(
    router: respx.MockRouter, status_code: int = 200, reference: str = "REF1"
) -> None:
    router.post(f"{MF}/api/Storage/InitUploadSigned").mock(
        return_value=httpx.Response(
            200,
            json={
                "ReferenceNumber": reference,
                "RequestToUploadFileList": [
                    {"BlobName": "B1", "Url": BLOB, "Method": "PUT", "HeaderList": []}
                ],
            },
        )
    )
    router.put(BLOB).mock(return_value=httpx.Response(201))
    router.post(f"{MF}/api/Storage/FinishUpload").mock(return_value=httpx.Response(200))
    upo = base64.b64encode(f"<UPO>{reference}</UPO>".encode()).decode()
    router.get(f"{MF}/api/Storage/Status/{reference}").mock(
        return_value=httpx.Response(200, json={"Code": status_code, "Upo": upo})
    )


def test_jpk_submit_without_token_touches_no_network(no_network):
    path = _build_jpk()
    code, payload = jdg("jpk", "submit", str(path))
    assert code == ExitCode.CONFIRMATION
    summary = payload["error"]["details"]["summary"]
    assert summary["formularz"] == "JPK_V7M" and summary["okres"] == "2026-10"
    assert summary["P_51"] == "115"
    assert no_network.calls.call_count == 0


def test_jpk_submit_rejects_invalid_xsd(no_network, tmp_path):
    path = _build_jpk()
    broken = tmp_path / "zly.xml"
    broken.write_text(
        path.read_text(encoding="utf-8")
        .replace("<tns:P_51>", "<tns:P_99>")
        .replace("</tns:P_51>", "</tns:P_99>"),
        encoding="utf-8",
    )
    code, payload = jdg("jpk", "submit", str(broken))
    assert code == ExitCode.DOMAIN and payload["error"]["code"] == "INVALID_INPUT"
    assert no_network.calls.call_count == 0


def test_jpk_changed_taxpayer_rejects_even_confirmed_upload(no_network, monkeypatch):
    from jdg_ksiegowy.config import settings

    path = _build_jpk()
    _, pending = jdg("jpk", "submit", str(path))
    details = pending["error"]["details"]
    assert details["summary"]["NIP"] == "******" + settings.seller.nip[-4:]
    assert details["summary"]["KodUrzedu"] == settings.seller.tax_office_code
    other = "1132191233" if settings.seller.nip != "1132191233" else "5260250274"
    monkeypatch.setattr(settings.seller, "nip", other)
    code, result = jdg("jpk", "submit", str(path), "--confirm", details["token"])
    assert code == ExitCode.DOMAIN and result["error"]["code"] == "CONFLICT"
    assert not FilingRepository().list() and no_network.calls.call_count == 0


@pytest.mark.parametrize(
    ("field", "bad"),
    [("pesel", "44051401457"), ("birth_date", "1999-02-31"), ("prior_income", Decimal("-122.34"))],
)
def test_authorization_errors_do_not_expose_values(field, bad, no_network, monkeypatch):
    from jdg_ksiegowy.config import settings

    path = _build_jpk()
    monkeypatch.setattr(settings.seller if field == "birth_date" else settings.mf, field, bad)
    code, result = jdg("jpk", "submit", str(path))
    assert code == ExitCode.CONFIG
    assert str(bad) not in json.dumps(result)
    assert not FilingRepository().list() and no_network.calls.call_count == 0


@pytest.mark.parametrize(
    "extra",
    [
        ["--scope", "records"],
        ["--scope", "declaration"],
        ["--correction", "--scope", "records", "--reason", "Test"],
    ],
)
def test_invalid_v7m_scope_combination_stops_before_writing(extra, no_network):
    code, payload = jdg("jpk", "build", "--year", "2026", "--month", "10", *extra)
    assert code == ExitCode.DOMAIN and payload["error"]["code"] == "INVALID_INPUT"
    assert not FilingRepository().list() and no_network.calls.call_count == 0


def test_mcp_build_and_cli_submit_records_only():
    from lxml import etree

    from jdg_ksiegowy.app.confirm import sha256_hex
    from jdg_ksiegowy.cli import mcp_server
    from jdg_ksiegowy.cli.main import build_schema

    original = _build_jpk()
    repo = FilingRepository()
    first = repo.create(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        env="test",
        file_path=str(original),
        sha256=sha256_hex(original.read_bytes()),
    )
    repo.update(first.id, status="accepted", status_code=200, reference_number="REF0")
    assert build_schema().commands
    tools = mcp_server.tool_defs()
    args = {"year": 2026, "month": 10, "correction": True, "scope": "records"}
    built = mcp_server.call(tools, "jpk_build", args)["data"]
    assert built["scope"] == "records" and built["vat_to_pay"] is None
    path = Path(built["file_path"])
    root = etree.parse(str(path)).getroot()
    assert root.find("{*}Deklaracja") is None
    root.find(".//{*}NazwaKontrahenta").text = "Klient po zmianie"
    path.write_bytes(etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    _, pending = jdg("jpk", "submit", str(path))
    details = pending["error"]["details"]
    assert details["summary"]["deklaracja_bez_zmian"]["id"] == first.id
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        code, result = jdg("jpk", "submit", str(path), "--confirm", details["token"], "--wait", "0")
        assert code == 0, result
        assert result["data"]["scope"] == "records" and result["data"]["status"] == "accepted"
        status = mcp_server.call(tools, "jpk_status", {"reference": "REF1"})
        assert status["data"]["filings"][0]["scope"] == "records"
        assert router.calls.call_count == 4
    assert Path(repo.get_by_reference("REF1").file_path).read_bytes() == path.read_bytes()
    code, declaration = jdg(
        "jpk",
        "build",
        "--year",
        "2026",
        "--month",
        "10",
        "--correction",
        "--scope",
        "declaration",
        "--reason",
        "Test",
    )
    assert code == 0 and declaration["data"]["xsd_valid"]
    assert etree.parse(declaration["data"]["file_path"]).find("{*}Ewidencja") is None


@pytest.mark.parametrize(("purpose", "document_type"), [(0, "JPKAH"), (1, "JPK"), (2, "JPK")])
def test_ewp_gateway_uses_purpose_from_confirmed_xml(purpose, document_type):
    from lxml import etree

    from jdg_ksiegowy.cli import mcp_server
    from jdg_ksiegowy.cli.main import build_schema

    _issue_october()
    assert build_schema().commands
    tools = mcp_server.tool_defs()
    if purpose == 0:
        args = {
            "year": 2026,
            "on_request": True,
            "date_from": "2026-10-19",
            "date_to": "2026-10-20",
        }
        built = mcp_server.call(tools, "jpk_build_ewp", args)["data"]
        assert built["scope"] == "on_request"
    else:
        extra = ["--correction"] if purpose == 2 else []
        code, result = jdg("jpk", "build-ewp", "--year", "2026", *extra)
        assert code == 0, result
        built = result["data"]
    path = built["file_path"]
    assert built["purpose"] == purpose and built["xsd_valid"]
    assert etree.parse(path).findtext("{*}Naglowek/{*}CelZlozenia") == str(purpose)
    _, pending = jdg("jpk", "submit", path)
    details = pending["error"]["details"]
    assert details["summary"]["DocumentType"] == document_type
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        code, result = jdg("jpk", "submit", path, "--confirm", details["token"], "--wait", "0")
        assert code == 0, result
        assert result["data"]["purpose"] == purpose and result["data"]["status"] == "accepted"
        body = etree.fromstring(router.calls[0].request.content)
        assert body.findtext("{*}DocumentType") == document_type
        assert body.findtext(".//{*}FormCode") == "JPK_EWP"
        if purpose == 0:
            row = mcp_server.call(tools, "jpk_status", {"reference": "REF1"})["data"]["filings"][0]
            assert row["period"] == "2026-10-19 – 2026-10-20"
            assert row["scope"] == "on_request"
        assert router.calls.call_count == 4


def test_ewp_request_id_is_local_bound_to_consent_and_separates_cases():
    from jdg_ksiegowy.cli import mcp_server
    from jdg_ksiegowy.cli.main import build_schema

    _issue_october()
    code, built = jdg(
        "jpk",
        "build-ewp",
        "--year",
        "2026",
        "--on-request",
        "--date-from",
        "2026-10-01",
        "--date-to",
        "2026-10-31",
    )
    assert code == 0, built
    path = built["data"]["file_path"]
    assert build_schema().commands
    tools = mcp_server.tool_defs()
    preview = mcp_server.call(tools, "jpk_submit", {"path": path, "request_id": "  ref-a/26 "})
    first = preview["error"]["details"]
    assert first["summary"]["request_id"] == "REF-A/26"
    with respx.mock(assert_all_mocked=True) as router:
        code, changed = jdg(
            "jpk", "submit", path, "--request-id", "REF-B/26", "--confirm", first["token"]
        )
        assert code == ExitCode.CONFIRMATION and not router.calls
        token_b = changed["error"]["details"]["token"]
        assert token_b != first["token"] and not FilingRepository().list()
        _mock_gateway(router)
        code, result = jdg(
            "jpk",
            "submit",
            path,
            "--request-id",
            "REF-A/26",
            "--confirm",
            first["token"],
            "--wait",
            "0",
        )
        assert code == 0, result
        assert result["data"]["request_id"] == "REF-A/26"
        assert b"REF-A/26" not in router.calls[0].request.content
        assert b"REF-A/26" not in Path(result["data"]["file_path"]).read_bytes()
        saved = mcp_server.call(tools, "jpk_status", {"reference": "REF1"})["data"]["filings"][0]
        assert saved["request_id"] == "REF-A/26"
        for extra in ([], ["--request-id", "ref-a/26"]):
            assert jdg("jpk", "submit", path, *extra)[0] == ExitCode.DOMAIN
        code, pending = jdg("jpk", "submit", path, "--request-id", "REF-B/26", "--confirm", token_b)
        assert code == ExitCode.CONFIRMATION
        details = pending["error"]["details"]
        assert details["summary"]["ten_sam_plik_w_innych_sprawach"][0]["request_id"] == "REF-A/26"
        assert details["token"] != token_b and router.calls.call_count == 4
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router, status_code=120, reference="REF2")
        code, result = jdg(
            "jpk",
            "submit",
            path,
            "--request-id",
            "REF-B/26",
            "--confirm",
            details["token"],
            "--wait",
            "0",
        )
        assert code == 0, result
        assert (
            result["data"]["request_id"] == "REF-B/26"
            and result["data"]["reference_number"] == "REF2"
        )
    assert [f.request_id for f in FilingRepository().list()] == ["REF-B/26", "REF-A/26"]


def test_jpk_submit_full_flow_and_duplicate_guards():
    path = _build_jpk()
    _, prepared = jdg("jpk", "submit", str(path))
    token = prepared["error"]["details"]["token"]
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        code, payload = jdg("jpk", "submit", str(path), "--confirm", token, "--wait", "0")
    assert code == 0, payload
    filing = payload["data"]
    assert (filing["status"], filing["reference_number"], filing["period"]) == (
        "accepted",
        "REF1",
        "2026-10",
    )
    assert Path(filing["upo_path"]).read_text(encoding="utf-8") == "<UPO>REF1</UPO>"
    assert Path(filing["upo_path"]).parent.name == "test"
    proof = Path(filing["file_path"])
    sent = path.read_bytes()
    assert proof != path and proof.read_bytes() == sent
    assert proof.parent.parts[-2:] == ("submitted", "test")

    code, payload = jdg("jpk", "submit", str(path), "--confirm", token)
    assert code == ExitCode.DOMAIN and "już wysłany" in payload["error"]["message"]

    rebuilt = _build_jpk()  # nowy plik zlozenia za ten sam okres
    code, payload = jdg("jpk", "submit", str(rebuilt))
    assert code == ExitCode.DOMAIN
    assert "korektę" in payload["error"]["hint"]
    path.write_bytes(b"edited")
    assert proof.read_bytes() == sent


@pytest.mark.parametrize("reference", ["REF1", "", None, 123, " REF1 "])
def test_bad_or_reused_reference_stops_before_blob_upload(reference):
    path = _build_jpk()
    repo = FilingRepository()
    older = repo.create(
        form="JPK_V7M",
        year=2026,
        month=9,
        purpose=1,
        env="test",
        file_path=str(path),
        sha256="synthetic",
    )
    older = repo.update(older.id, status="submitted", reference_number="REF1")
    _, prepared = jdg("jpk", "submit", str(path))
    with respx.mock(assert_all_mocked=True) as router:
        router.post(f"{MF}/api/Storage/InitUploadSigned").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ReferenceNumber": reference,
                    "RequestToUploadFileList": [{"BlobName": "B1", "Url": BLOB}],
                },
            )
        )
        code, result = jdg(
            "jpk", "submit", str(path), "--confirm", prepared["error"]["details"]["token"]
        )
        assert router.calls.call_count == 1
    assert code == (ExitCode.DOMAIN if reference == "REF1" else ExitCode.EXTERNAL)
    assert "referencj" in result["error"]["message"].lower()
    new, existing = repo.list()
    assert existing == older
    assert new.reference_number is None and new.status == "error"


def test_jpk_status_resumes_after_timeout():
    path = _build_jpk()
    _, prepared = jdg("jpk", "submit", str(path))
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router, status_code=120)  # MF jeszcze przetwarza
        code, payload = jdg(
            "jpk",
            "submit",
            str(path),
            "--confirm",
            prepared["error"]["details"]["token"],
            "--wait",
            "0",
        )
    assert code == 0 and payload["data"]["status"] == "submitted"

    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        _mock_gateway(router)
        code, payload = jdg("jpk", "status", "--reference", "REF1")
        assert router.calls.call_count == 1  # tylko status, bez ponownej wysylki
    assert code == 0
    assert payload["data"]["filings"][0]["status"] == "accepted"


@pytest.mark.parametrize("receipt", [None, "!!!", "YQ==", "<UPO", "<html/>", {"bad": True}])
def test_missing_or_invalid_receipt_is_recovered_by_status_only(receipt):
    path = _build_jpk()
    _, prepared = jdg("jpk", "submit", str(path))
    token = prepared["error"]["details"]["token"]
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        router.get(f"{MF}/api/Storage/Status/REF1").mock(
            return_value=httpx.Response(200, json={"Code": 200, "Upo": receipt})
        )
        code, result = jdg("jpk", "submit", str(path), "--confirm", token, "--wait", "0")
    assert code == 0, result
    filing = result["data"]
    assert filing["status"] == "accepted" and filing["upo_path"] is None
    assert "UPO" in filing["error"]
    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{MF}/api/Storage/Status/REF1").mock(
            return_value=httpx.Response(200, json={"Code": 200, "Upo": "<UPO>REF1</UPO>"})
        )
        assert jdg("jpk", "submit", str(path), "--confirm", token)[0] == ExitCode.DOMAIN
        code, result = jdg("jpk", "status", "--reference", "REF1")
        saved = result["data"]["filings"][0]
        assert code == 0 and saved["status"] == "accepted" and saved["error"] is None
        assert Path(saved["upo_path"]).read_bytes() == b"<UPO>REF1</UPO>"
        assert jdg("jpk", "status", "--reference", "REF1")[0] == 0
        assert router.calls.call_count == 1
    assert _audit_outcomes("jpk.accepted") == ["ok"]
    assert _audit_outcomes("jpk.upo") == ["pending", "ok"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectError("offline"),
        httpx.Response(502),
        httpx.Response(200, content=b"{"),
        httpx.Response(200, json={"Code": "401x"}),
        httpx.Response(200, json={"Code": 503}),
        httpx.Response(200, json={"Code": 401, "ReferenceNumber": "OTHER"}),
    ],
)
def test_mf_status_failure_keeps_reference_and_blocks_new_submission(response):
    path = _build_jpk()
    _, prepared = jdg("jpk", "submit", str(path))
    token = prepared["error"]["details"]["token"]
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        router.get(f"{MF}/api/Storage/Status/REF1").mock(side_effect=[response])
        code, result = jdg("jpk", "submit", str(path), "--confirm", token, "--wait", "0")
        assert code == 0, result
        assert result["data"]["status"] == "submitted"
        assert result["data"]["error"].startswith("status_")
        assert result["data"]["reference_number"] == "REF1"
        assert jdg("jpk", "submit", str(path), "--confirm", token)[0] == ExitCode.DOMAIN
        assert router.calls.call_count == 4
    assert not _audit_outcomes("jpk.rejected")


@pytest.mark.parametrize("status", [300, "407", 411])
def test_mf_reference_requires_reconciliation_and_does_not_allow_resend(status):
    path = _build_jpk()
    _, prepared = jdg("jpk", "submit", str(path))
    token = prepared["error"]["details"]["token"]
    with respx.mock(assert_all_mocked=True) as router:
        _mock_gateway(router)
        router.get(f"{MF}/api/Storage/Status/REF1").mock(
            return_value=httpx.Response(200, json={"Code": status})
        )
        code, result = jdg("jpk", "submit", str(path), "--confirm", token, "--wait", "0")
        assert code == 0, result
        assert result["data"]["status"] == "submitted"
        assert result["data"]["status_code"] == int(status)
        assert "Uzgodnij" in result["data"]["error"]
        assert jdg("jpk", "submit", str(path), "--confirm", token)[0] == ExitCode.DOMAIN
        assert router.calls.call_count == 4
    assert not _audit_outcomes("jpk.rejected")


@pytest.mark.parametrize("code", [407, 411])
def test_legacy_rejected_duplicate_blocks_submit_and_atomic_reservation(code, no_network):
    from jdg_ksiegowy.registry.repository import SubmissionConflictError

    path = _build_jpk()
    repo = FilingRepository()
    fields = dict(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        file_path=str(path),
        sha256="synthetic",
        env="test",
    )
    old = repo.create(**fields)
    repo.update(old.id, status="rejected", status_code=code, reference_number="REF1")
    exit_code, payload = jdg("jpk", "submit", str(path))
    assert exit_code == ExitCode.DOMAIN
    assert payload["error"]["code"] == "CONFLICT"
    assert "duplikat" in payload["error"]["hint"]
    with pytest.raises(SubmissionConflictError):
        repo.create(**fields)
    assert no_network.calls.call_count == 0


def test_mcp_status_recovers_deleted_receipt_after_transport_error(tmp_path):
    from jdg_ksiegowy.cli import mcp_server
    from jdg_ksiegowy.cli.main import build_schema

    assert build_schema().commands
    tools = mcp_server.tool_defs()
    repo = FilingRepository()
    record = repo.create(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        file_path=str(tmp_path / "jpk.xml"),
        sha256="synthetic",
        env="test",
    )
    repo.update(
        record.id,
        status="accepted",
        status_code=200,
        reference_number="REF1",
        upo_path=str(tmp_path / "lost.xml"),
    )

    def status():
        return mcp_server.call(tools, "jpk_status", {"reference": "REF1"})["data"]["filings"][0]

    with respx.mock(assert_all_mocked=True) as router:
        router.get(f"{MF}/api/Storage/Status/REF1").mock(
            side_effect=[
                httpx.Response(503),
                httpx.Response(200, json={"Code": 200, "Upo": "<UPO>recovered</UPO>"}),
            ]
        )
        failed = status()
        assert failed["upo_verification"] == "missing"
        assert failed["status"] == "accepted" and failed["status_code"] == 200
        assert failed["upo_path"] is None and "UPO" in failed["error"]
        restored = status()
        assert restored["upo_verification"] == "not_configured"
        assert Path(restored["upo_path"]).read_bytes() == b"<UPO>recovered</UPO>"
        assert restored["error"] is None and restored == status()
        assert router.calls.call_count == 2


def test_late_status_cannot_reverse_acceptance_or_overwrite_receipt(tmp_path):
    from jdg_ksiegowy.app.jpk import _finalize
    from jdg_ksiegowy.mf_gateway.client import SubmitResult

    repo = FilingRepository()
    first = repo.create(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        file_path=str(tmp_path / "jpk.xml"),
        sha256="synthetic",
        env="test",
    )
    pending = repo.update(first.id, status="submitted", reference_number="REF")
    success = SubmitResult(True, "REF", "<UPO>1</UPO>", 200)
    original = _finalize(repo, pending, success)
    late = _finalize(repo, pending, SubmitResult(False, "REF", status_code=401))
    assert late == original
    assert _finalize(repo, pending, SubmitResult(True, "REF", "<UPO>2</UPO>", 200)) == original
    assert Path(original.upo_path).read_bytes() == b"<UPO>1</UPO>"
    assert _audit_outcomes("jpk.accepted") == ["ok"]
    assert not _audit_outcomes("jpk.rejected")


def test_correction_build_numbers_files_and_validates():
    _issue_october()
    first = jdg(
        "jpk",
        "build",
        "--year",
        "2026",
        "--month",
        "10",
        "--correction",
        "--reason",
        "Korekta testowa",
    )[1]["data"]
    second = jdg("jpk", "build", "--year", "2026", "--month", "10", "--correction")[1]["data"]
    assert first["purpose"] == 2 and first["xsd_valid"]
    assert Path(second["file_path"]).name.endswith(f"_K{first['correction_no'] + 1}.xml")


def test_mail_requires_confirmation(monkeypatch):
    from jdg_ksiegowy.config import settings

    for field, value in (("host", "smtp.test"), ("username", "u"), ("password", "p")):
        monkeypatch.setattr(settings.smtp, field, value)
    sent_mail = []
    monkeypatch.setattr(
        "jdg_ksiegowy.app.invoices.send_invoice_email", lambda **kw: sent_mail.append(kw)
    )
    number = _issue()
    code, payload = jdg("invoice", "mail", number, "--to", "klient@example.com")
    assert code == ExitCode.DOMAIN and "ksef send" in payload["error"]["hint"]  # brak numeru KSeF

    from jdg_ksiegowy.registry.repository import InvoiceRepository

    InvoiceRepository().mark_sent_ksef(number, reference="R", ksef_number=KSEF_NUMBER)
    code, payload = jdg("invoice", "mail", number, "--to", "klient@example.com")
    assert code == ExitCode.CONFIRMATION
    assert payload["error"]["details"]["summary"]["do"] == "klient@example.com"
    assert sent_mail == []

    # Token zatwierdzony bez kopii nie przechodzi po dopisaniu adresu w cc
    token = payload["error"]["details"]["token"]
    code, payload = jdg(
        "invoice", "mail", number, "--to", "klient@example.com", "--cc", "inny@example.com",
        "--confirm", token,
    )  # fmt: skip
    assert code == ExitCode.CONFIRMATION and sent_mail == []
    assert payload["error"]["details"]["summary"]["kopia"] == ["inny@example.com"]
    assert payload["error"]["details"]["token"] != token


def test_dry_run_expense_add_writes_nothing():
    code, payload = jdg(
        "expense",
        "add",
        "--seller-name",
        "X",
        "--seller-nip",
        "5260250274",
        "--document-number",
        "F/1",
        "--issue-date",
        "2026-10-01",
        "--net",
        "100",
        "--vat",
        "23",
        "--dry-run",
    )
    assert code == 0 and payload["data"]["deductible_vat"] == "23.00"
    assert jdg("expense", "list")[1]["data"]["count"] == 0


def test_issue_requires_description_for_new_buyer():
    code, payload = jdg(
        "invoice", "issue", "--buyer-nip", "5260250274", "--buyer-name", "K", "--net", "10"
    )
    assert code == ExitCode.DOMAIN
    assert "--description" in payload["error"]["hint"]


def test_status_today_default_works():
    code, payload = jdg("status")
    assert code == 0 and payload["data"]["today"] == date.today().isoformat()
    assert isinstance(payload["data"]["reminders"], list)
    assert Decimal(payload["data"]["month_sales_net"]) >= 0


def _send_returning(monkeypatch, result: KSeFResult) -> list[str]:
    calls: list[str] = []

    def fake_send(self, xml_content, *, on_reference=None):
        calls.append(xml_content)
        return result

    monkeypatch.setattr(KSeFClient, "send_invoice", fake_send)
    return calls


def _send_confirmed(number: str) -> tuple[int, dict]:
    _, pending = jdg("ksef", "send", number)
    return jdg("ksef", "send", number, "--confirm", pending["error"]["details"]["token"])


def test_accepted_without_number_is_pending_and_blocks_resend(monkeypatch):
    calls = _send_returning(
        monkeypatch,
        KSeFResult(success=False, env="test", reference_number="20261110-EE-REF", error="timeout"),
    )
    number = _issue()
    code, payload = _send_confirmed(number)
    assert (
        code == 0 and payload["data"]["pending"] is True and payload["data"]["ksef_number"] is None
    )
    assert InvoiceRepository().get(number).ksef_reference == "20261110-EE-REF"
    code, again = jdg("ksef", "send", number)
    assert code == ExitCode.DOMAIN and again["error"]["code"] == "CONFLICT" and len(calls) == 1
    assert _audit_outcomes("ksef.send")[-1] == "pending"


def test_set_ksef_number_verifies_pending_document_and_environment(monkeypatch):
    from jdg_ksiegowy.config import settings

    _send_returning(
        monkeypatch, KSeFResult(success=False, env="test", reference_number="REF", error="timeout")
    )
    number = _issue()
    repo = InvoiceRepository()
    with pytest.raises(ValueError):
        repo.set_ksef_number(number, KSEF_NUMBER, None)
    assert _send_confirmed(number)[1]["data"]["pending"]
    pending = repo.get(number)
    with pytest.raises(ValueError):
        repo.set_ksef_number(number, KSEF_NUMBER, None, env="prod")
    with monkeypatch.context() as patch:
        patch.setattr(settings.ksef, "env", "prod")
        with pytest.raises(ValueError):
            repo.set_ksef_number(number, KSEF_NUMBER, None)
    path = Path(pending.xml_path)
    xml = path.read_bytes()
    path.write_bytes(xml + b" ")
    with pytest.raises(ValueError):
        repo.set_ksef_number(number, KSEF_NUMBER, None)
    assert repo.get(number) == pending
    path.write_bytes(xml)
    repo.set_ksef_number(number, KSEF_NUMBER, None)
    current = repo.get(number)
    assert current.ksef_number == KSEF_NUMBER and not current.ksef_attempt_id
    assert current.xml_sha256 == pending.xml_sha256
    assert current.docx_path != pending.docx_path
    with zipfile.ZipFile(current.docx_path) as docx:
        assert KSEF_NUMBER.encode() in docx.read("word/document.xml")
    with pytest.raises(ValueError):
        repo.set_ksef_number(number, KSEF_NUMBER, None)


def test_backfill_after_timeout_updates_docx_without_second_submission(monkeypatch):
    from jdg_ksiegowy.app.confirm import sha256_hex
    from jdg_ksiegowy.ksef import backfill

    calls = _send_returning(
        monkeypatch, KSeFResult(success=False, env="test", reference_number="REF", error="timeout")
    )
    number = _issue()
    assert _send_confirmed(number)[1]["data"]["pending"]
    repo = InvoiceRepository()
    pending = repo.get(number)
    original = Path(pending.docx_path).read_bytes()
    xml = Path(pending.xml_path).read_bytes()
    meta = SimpleNamespace(
        invoice_number=number,
        issue_date=pending.issue_date,
        ksef_number=KSEF_NUMBER,
        acquisition_date=None,
        seller=SimpleNamespace(nip="1234567890"),
        invoice_hash=base64.b64encode(bytes.fromhex(sha256_hex(xml))).decode(),
    )
    monkeypatch.setattr(KSeFClient, "query_metadata", lambda *a, **k: [meta])
    assert jdg("ksef", "backfill")[1]["data"]["matched"]
    assert repo.get(number) == pending
    assert Path(pending.docx_path).read_bytes() == original

    def failed(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(backfill, "generate_invoice_docx", failed)
        result = jdg("ksef", "backfill", "--apply")[1]["data"]
        assert number in result["conflicts"] and not result["matched"]
        assert repo.get(number) == pending
    assert jdg("ksef", "backfill", "--apply")[1]["data"]["matched"]
    current = repo.get(number)
    assert current.ksef_number == KSEF_NUMBER and not current.ksef_attempt_id
    assert current.docx_path != pending.docx_path
    assert Path(current.xml_path).read_bytes() == xml
    with zipfile.ZipFile(current.docx_path) as docx:
        assert KSEF_NUMBER.encode() in docx.read("word/document.xml")
        expected = qr_png(verification_url("1234567890", current.issue_date, xml, "test"))
        assert expected in [docx.read(n) for n in docx.namelist() if n.startswith("word/media/")]
    assert jdg("ksef", "send", number)[0] == ExitCode.DOMAIN and len(calls) == 1


def test_rejected_invoice_is_not_blocked_from_resend(monkeypatch):
    _send_returning(
        monkeypatch,
        KSeFResult(
            success=False, env="test", reference_number="REF", rejected=True, error="450: NIP"
        ),
    )
    number = _issue()
    code, payload = _send_confirmed(number)
    assert code == ExitCode.DOMAIN and payload["error"]["code"] == "INVALID_INPUT"
    assert InvoiceRepository().get(number).ksef_reference is None
    code, again = jdg("ksef", "send", number)
    assert again["error"]["code"] == "CONFIRMATION_REQUIRED"  # mozna wyslac po poprawce
