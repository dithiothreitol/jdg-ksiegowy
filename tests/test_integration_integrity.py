"""Regresje z audytu integracji. Atrapy HTTP i KSeF, osobna baza dla każdego przypadku."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from lxml import etree

from jdg_ksiegowy.app import game as app
from jdg_ksiegowy.app import invoices, jpk
from jdg_ksiegowy.app import ksef as ksef_app
from jdg_ksiegowy.app.errors import (
    ConfirmationRequiredError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    SubmissionUnknownError,
)
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.ksef.backfill import backfill_ksef_numbers
from jdg_ksiegowy.ksef.client import KSeFClient, KSeFResult
from jdg_ksiegowy.mf_gateway.client import MFGatewayClient, SubmitResult
from jdg_ksiegowy.recovery import reconcile
from jdg_ksiegowy.registry.repository import (
    FilingRepository,
    InvoiceRepository,
    SubmissionConflictError,
)
from tests import test_game
from tests.test_cli_safety import _build_jpk
from tests.test_game import COMPANY, PERSON, TODAY, _ksef_number, sale, sync_confirmed
from tests.test_ksef_client import _client_with, _Session, _Submission

_setup = test_game._setup
game = test_game.game
ksef = test_game.ksef


def _stored(raw):
    (step,) = app._plan([raw], TODAY)
    assert step.action == "issue"
    return app._store(step.invoice)


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_a1_ambiguous_candidates_are_not_saved(order):
    number = _stored(sale()).number
    repo = InvoiceRepository()
    assert not repo.get(number).ksef_reference
    candidates = [
        SimpleNamespace(invoice_number=number, ksef_number=_ksef_number(i), acquisition_date=None)
        for i in order
    ]
    client = SimpleNamespace(query_metadata=lambda *args, **kwargs: candidates)
    result = backfill_ksef_numbers(client, repo, today=TODAY, apply=True)
    assert number in result.conflicts and not result.matched
    assert repo.get(number).ksef_number is None


@pytest.mark.parametrize("mismatch", ["hash", "seller", "environment"])
def test_a1_single_candidate_must_match_document(mismatch):
    stored = _stored(sale())
    repo = InvoiceRepository()
    repo.mark_sent_ksef(stored.number, reference="PENDING", ksef_number=None, env="test")
    candidate = SimpleNamespace(
        invoice_number=stored.number,
        ksef_number=_ksef_number(1),
        issue_date=TODAY,
        seller=SimpleNamespace(nip="0000000000" if mismatch == "seller" else settings.seller.nip),
        invoice_hash="different",
    )
    client = SimpleNamespace(
        query_metadata=lambda *args, **kwargs: [candidate],
        nip=settings.seller.nip,
        env="prod" if mismatch == "environment" else "test",
    )
    result = backfill_ksef_numbers(client, repo, today=TODAY, apply=True)
    reason = {"hash": "Skrót", "seller": "sprzedawca", "environment": "środowisko"}[mismatch]
    assert reason in result.conflicts[stored.number]
    assert repo.get(stored.number).ksef_number is None


@pytest.fixture
def local_mf(monkeypatch):
    # Tylko logika aplikacji. Atrapy metod bramki zwracają gotowy wynik bez pętli I/O.
    monkeypatch.setattr(jpk, "asyncio", SimpleNamespace(run=lambda result: result))
    monkeypatch.setattr(settings.mf, "env", "test")
    monkeypatch.setattr(settings.mf, "pesel", "44051401458")


@pytest.mark.parametrize("reference", [None, "REF-P"])
def test_a2_foreign_reference_never_reaches_current_client(local_mf, monkeypatch, reference):
    repo = FilingRepository()
    filing = repo.create(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        file_path="f.xml",
        sha256="a" * 64,
        env="prod",
    )
    repo.update(filing.id, status="submitted", reference_number="REF-P")
    calls = []

    def check(client, ref):
        calls.append((client.env, ref))
        return SubmitResult(success=False, status_code=404, pending=True, error="status_http_404")

    monkeypatch.setattr(MFGatewayClient, "check_status", check)
    if reference:
        with pytest.raises(NotFoundError):
            jpk.status(reference=reference)
    else:
        assert jpk.status() == []
    assert calls == []
    after = repo.get_by_reference("REF-P")
    assert (after.env, after.status, after.status_code) == ("prod", "submitted", None)


def test_a3_resumed_report_refuses_new_qr_host(game, ksef, monkeypatch):
    raw = sale()
    game.invoices = [raw]
    game.issued_status = 500
    assert sync_confirmed()["invoices"][0]["outcome"] == "error"
    with pytest.raises(ConfirmationRequiredError) as first:
        app.sync()
    game.issued_status = 200
    monkeypatch.setattr(settings.ksef, "env", "prod")
    monkeypatch.setattr(settings.ksef, "token", "dummy")
    assert app.sync(confirm=first.value.token).conflicts == 1
    assert app.sync().conflicts == 1
    assert len(ksef) == 1 and game.issued == {}
    monkeypatch.setattr(settings.ksef, "env", "test")
    assert sync_confirmed()["reported"] == 1
    assert game.issued[raw["id"]]["qrUrl"].startswith("https://qr-test.ksef.mf.gov.pl/")


def test_a4_lost_local_write_reconciles_without_resend(game, ksef, monkeypatch):
    game.invoices = [sale()]

    def fail_write(*args, **kwargs):
        raise OSError("zapis nie powiódł się")

    with monkeypatch.context() as patch:
        patch.setattr(InvoiceRepository, "mark_sent_ksef", fail_write)
        assert sync_confirmed()["invoices"][0]["outcome"] == "error"
    (row,) = InvoiceRepository().list()
    assert row.ksef_attempt_id and row.ksef_env == "test"
    assert app.sync().conflicts == 1 and not game.posts()
    with pytest.raises(ConflictError):
        ksef_app.send_invoice(row.number)
    meta = SimpleNamespace(
        invoice_number=row.number,
        ksef_number=_ksef_number(1),
        acquisition_date=None,
        seller=SimpleNamespace(nip=settings.seller.nip),
        issue_date=TODAY,
        invoice_hash=b64encode(sha256(ksef[0].encode()).digest()).decode(),
    )
    monkeypatch.setattr(KSeFClient, "query_metadata", lambda *a, **kw: [meta])
    assert len(ksef_app.backfill(apply=True).matched) == 1
    assert not InvoiceRepository().get(row.number).ksef_attempt_id
    assert sync_confirmed()["reported"] == 1
    assert len(ksef) == game.posts() == 1


def test_a4_ksef_reference_survives_exit_during_wait(monkeypatch):
    row = _stored(sale())
    submission = _Submission(None, wait_error=SystemExit("stop"))
    session = _Session(submission)
    _client_with(monkeypatch, session)
    with pytest.raises(ConfirmationRequiredError) as approval:
        ksef_app.send_invoice(row.number)
    with pytest.raises(SystemExit):
        ksef_app.send_invoice(row.number, confirm=approval.value.token)
    assert InvoiceRepository().get(row.number).ksef_reference == submission.reference_number
    with pytest.raises(ConflictError):
        ksef_app.send_invoice(row.number, confirm=approval.value.token)
    assert len(session.sent) == 1


def test_a4_parallel_sends_share_one_claim(monkeypatch):
    row = _stored(sale())
    gate = Barrier(2, timeout=15)
    sent = []
    original = InvoiceRepository.claim_ksef

    def synchronized(*args):
        gate.wait()
        return original(*args)

    def transmit(client, xml, *, on_reference):
        sent.append(xml)
        on_reference("REF")
        return KSeFResult(False, "test", reference_number="REF")

    monkeypatch.setattr(InvoiceRepository, "claim_ksef", synchronized)
    monkeypatch.setattr(KSeFClient, "send_invoice", transmit)
    with pytest.raises(ConfirmationRequiredError) as approval:
        ksef_app.send_invoice(row.number)

    def run():
        try:
            return ksef_app.send_invoice(row.number, confirm=approval.value.token).pending
        except ConflictError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [False, True]
    assert len(sent) == 1


@pytest.mark.parametrize("crash", [False, True])
def test_a4_finish_timeout_or_crash_polls_instead_of_resubmitting(local_mf, monkeypatch, crash):
    path = _build_jpk()
    uploads = []
    repo = FilingRepository()

    def upload(client, xml, auth, xml_filename, *, on_reference, before_finish):
        uploads.append(xml)
        on_reference("REF1")
        assert repo.get_by_reference("REF1").status == "submitting"
        before_finish("REF1")
        assert repo.get_by_reference("REF1").status == "uncertain"
        if crash:
            raise SystemExit("stop")
        return SubmitResult(False, reference_number="REF1", error="finish_failed: timeout")

    monkeypatch.setattr(MFGatewayClient, "upload", upload)
    with pytest.raises(ConfirmationRequiredError) as approval:
        jpk.submit(path)
    with pytest.raises(SystemExit if crash else SubmissionUnknownError):
        jpk.submit(path, confirm=approval.value.token)
    with pytest.raises(ConflictError):
        jpk.submit(path, confirm=approval.value.token)
    with pytest.raises(ConflictError):
        jpk.submit(_build_jpk())
    assert len(uploads) == 1
    answers = iter(
        [
            SubmitResult(False, pending=True, status_code=503),
            SubmitResult(True, reference_number="REF1", status_code=200),
            SubmitResult(True, "REF1", "<UPO/>", 200),
        ]
    )
    monkeypatch.setattr(MFGatewayClient, "check_status", lambda self, ref: next(answers))
    assert jpk.status()[0].status == "uncertain"
    assert jpk.status(reference="REF1")[0].status == "accepted"
    missing = repo.get_by_reference("REF1")
    assert "Brak UPO" in missing.error and missing.upo_path is None
    assert jpk.status(reference="REF1")[0].status == "accepted"
    recovered = repo.get_by_reference("REF1")
    assert recovered.error is None
    assert Path(recovered.upo_path).read_bytes() == b"<UPO/>"
    assert len(uploads) == 1


def test_a4_known_pre_finish_error_allows_retry(local_mf, monkeypatch):
    path = _build_jpk()
    monkeypatch.setattr(
        MFGatewayClient,
        "upload",
        lambda *a, **kw: SubmitResult(False, error="encrypt_failed", not_submitted=True),
    )
    with pytest.raises(ConfirmationRequiredError) as approval:
        jpk.submit(path)
    with pytest.raises(ExternalServiceError) as err:
        jpk.submit(path, confirm=approval.value.token)
    assert err.value.retryable
    with pytest.raises(ConfirmationRequiredError):
        jpk.submit(path)


def test_a4_parallel_annual_filings(local_mf):
    repo = FilingRepository()
    gate = Barrier(2, timeout=15)

    def submit(i):
        gate.wait()
        try:
            return repo.create(
                form="JPK_EWP",
                year=2026,
                month=None,
                purpose=1,
                file_path=f"file-{i}.xml",
                sha256=str(i) * 64,
                env="test",
            ).status
        except SubmissionConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, [1, 2])) == ["conflict", "submitting"]
    assert len(repo.list()) == 1


def test_a4_manual_resolution_is_bound_to_attempt_and_reference(monkeypatch):
    row = _stored(sale())
    repo = InvoiceRepository()
    claim = repo.claim_ksef(row.number, row.id, "test", row.xml_sha256)
    first = reconcile("ksef", row.number)
    assert first["attempt"] == claim
    repo.record_ksef_reference(row.number, claim, "REF")
    with pytest.raises(ValueError, match="Nieaktualne"):
        reconcile("ksef", row.number, first["token"])
    current = reconcile("ksef", row.number)
    with monkeypatch.context() as patch:
        patch.setattr(settings.ksef, "env", "prod")
        with pytest.raises(ValueError):
            reconcile("ksef", row.number, current["token"])
    assert reconcile("ksef", row.number, current["token"])["released"]
    assert not repo.get(row.number).ksef_attempt_id
    with pytest.raises(ConfirmationRequiredError):
        ksef_app.send_invoice(row.number)
    repo.claim_ksef(row.number, row.id, "test", row.xml_sha256)
    with pytest.raises(ValueError):
        reconcile("ksef", row.number, current["token"])
    repo.set_ksef_number(row.number, _ksef_number(1), None, env="test")
    with pytest.raises(ValueError):
        reconcile("ksef", row.number)


def test_a4_manual_jpk_resolution_cannot_undo_acceptance(local_mf):
    repo = FilingRepository()
    fields = dict(
        form="JPK_EWP",
        year=2026,
        month=None,
        purpose=1,
        file_path="jpk.xml",
        sha256="d" * 64,
        env="test",
    )
    first = repo.create(**fields)
    key = str(first.id)
    preview = reconcile("jpk", key)
    assert reconcile("jpk", key, preview["token"])["released"]
    next_attempt = repo.create(**fields)
    key = str(next_attempt.id)
    preview = reconcile("jpk", key)
    repo.update(next_attempt.id, status="accepted")
    with pytest.raises(ValueError):
        reconcile("jpk", key, preview["token"])
    assert repo.list()[0].status == "accepted"


def test_a4_duplicate_rejection_requires_reconciliation(monkeypatch):
    from ksef2 import KSeFInvoiceRejectedError

    row = _stored(sale())
    status = SimpleNamespace(
        status=SimpleNamespace(code=440, description="Duplicate", details=[], extensions=None),
        ksef_number=None,
    )
    rejected = KSeFInvoiceRejectedError(invoice_reference_number="REF", status=status)
    session = _Session(_Submission(None, wait_error=rejected))
    _client_with(monkeypatch, session)
    with pytest.raises(ConfirmationRequiredError) as approval:
        ksef_app.send_invoice(row.number)
    with pytest.raises(SubmissionUnknownError, match="duplikat"):
        ksef_app.send_invoice(row.number, confirm=approval.value.token)
    with pytest.raises(ConflictError):
        ksef_app.send_invoice(row.number)
    assert len(session.sent) == 1


def test_a5_number_cannot_change_inside_confirmed_batch(game, ksef, monkeypatch):
    first, second = sale(), sale(buyer=PERSON)
    game.invoices = [first, second]
    with pytest.raises(ConfirmationRequiredError) as proposal:
        app.sync()
    assert proposal.value.summary["do_wystawienia"][1].startswith("A2/")
    store = app.store_new

    def fail_first(invoice):
        if invoice.external_id.endswith(first["id"]):
            raise OSError("pierwsza faktura nie została zapisana")
        return store(invoice)

    monkeypatch.setattr(app, "store_new", fail_first)
    result = app.sync(confirm=proposal.value.token)
    assert [i.outcome for i in result.invoices] == ["error", "conflict"]
    assert not game.posts() and not ksef and InvoiceRepository().list() == []


def test_a6_changed_buyer_blocks_resume(game, ksef):
    raw = sale(buyer=COMPANY)
    _stored(raw)
    game.invoices = [{**raw, "buyer": PERSON}]
    result = app.sync()
    assert result.conflicts == 1 and result.invoices[0].buyer == COMPANY["name"]
    assert not game.posts() and not ksef


def test_a6_missing_id_does_not_stop_batch(game, ksef):
    game.invoices = [sale(), {}]
    result = sync_confirmed()
    assert result["issued"] == result["conflicts"] == 1
    assert len(ksef) == game.posts() == 1


def test_a6_missing_field_does_not_reject_in_game(game, ksef):
    raw = sale()
    del raw["gross"]
    game.invoices = [raw]
    assert app.sync().conflicts == 1
    assert not game.posts() and not ksef


def test_a6_duplicate_ids_do_not_consume_numbers(game, ksef):
    raw = sale()
    game.invoices = [raw, sale(), raw]
    result = sync_confirmed()
    assert result["issued"] == 1 and result["conflicts"] == 2
    assert len(ksef) == 1 and result["invoices"][1]["number"].startswith("A1/")


def test_a9_interleaved_writes_preserve_first_buyers_xml(game, ksef, monkeypatch):
    """Oba zapisy wybrały już numer. Pierwszy kończy się tuż przed zapisem drugiego."""
    first = sale(buyer=COMPANY)
    (a,) = app._plan([first], TODAY)
    (b,) = app._plan([sale(buyer=PERSON)], TODAY)
    assert a.invoice.number == b.invoice.number
    store = app.store_new

    selected = Barrier(2, timeout=10)
    committed = Event()

    def interleave(invoice):
        selected.wait()
        if invoice.external_id == a.invoice.external_id:
            row = store(invoice)
            committed.set()
            return row
        assert committed.wait(timeout=10)
        return store(invoice)

    with monkeypatch.context() as patch:
        patch.setattr(app, "store_new", interleave)
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner = pool.submit(app._store, a.invoice)
            loser = pool.submit(app._store, b.invoice)
            winner.result()
            with pytest.raises(ConflictError, match="zajęty"):
                loser.result()

    (row,) = InvoiceRepository().list()
    assert row.buyer.nip == COMPANY["nip"]
    xml = Path(row.xml_path).read_bytes()
    assert etree.fromstring(xml).findtext(".//{*}Podmiot2//{*}Nazwa") == COMPANY["name"]
    game.invoices = [first]
    with pytest.raises(ConfirmationRequiredError) as proposal:
        app.sync()
    assert COMPANY["name"] in proposal.value.summary["do_wyslania_ksef"][0]
    app.sync(confirm=proposal.value.token)
    assert ksef == [xml.decode("utf-8")]


def test_failed_docx_rolls_back_both_files_and_number(tmp_path, monkeypatch):
    monkeypatch.setattr(invoices, "DATA_DIR", tmp_path)
    raw = sale()

    def broken(invoice, path):
        path.write_bytes(b"partial")
        raise OSError("zapis DOCX")

    with monkeypatch.context() as patch:
        patch.setattr(invoices, "generate_invoice_docx", broken)
        with pytest.raises(OSError, match="DOCX"):
            _stored(raw)
    assert not InvoiceRepository().list()
    assert not list(tmp_path.rglob("faktura_*"))
    assert _stored(raw).number.startswith("A1/")


@pytest.mark.parametrize("legacy", [False, True])
def test_resume_verifies_xml_even_when_number_is_unchanged(game, ksef, legacy):
    raw = sale()
    game.invoices = [raw]
    stored = _stored(raw)
    if legacy:
        stored.source_sha256 = stored.xml_sha256 = None
        InvoiceRepository().save(stored)
    assert app.pending().invoices[0].action == "send"
    path = Path(stored.xml_path)
    data = path.read_bytes()
    assert COMPANY["nip"].encode() in data
    path.write_bytes(data.replace(COMPANY["nip"].encode(), b"5260250274"))
    assert app.sync().conflicts == 1
    assert not game.posts() and not ksef


def test_tampering_after_approval_blocks_send(game, ksef, monkeypatch):
    raw = sale()
    game.invoices = [raw]
    stored = _stored(raw)
    with pytest.raises(ConfirmationRequiredError) as approval:
        app.sync()
    send = app.ksef_app.send_approved

    def changed(approved, client, *, content):
        path = Path(stored.xml_path)
        path.write_bytes(path.read_bytes() + b"\n")
        return send(approved, client, content=content)

    monkeypatch.setattr(app.ksef_app, "send_approved", changed)
    assert app.sync(confirm=approval.value.token).conflicts == 1
    assert not game.posts() and not ksef
