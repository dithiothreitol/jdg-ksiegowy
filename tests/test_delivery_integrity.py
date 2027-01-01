"""Spójność wysyłki PDF, zatwierdzonego odczytu OCR i filtrów okresu."""

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jdg_ksiegowy.app import expenses, invoices
from jdg_ksiegowy.app.audit import last_detail
from jdg_ksiegowy.app.errors import (
    ConfirmationRequiredError,
    ConflictError,
    ExternalServiceError,
    InvalidInputError,
    RecipientRefusalError,
    SubmissionUnknownError,
)
from jdg_ksiegowy.cli import mcp_server
from jdg_ksiegowy.cli.main import build_schema
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.expenses.ocr import ExtractedExpense
from jdg_ksiegowy.invoice import mailer, pdf
from jdg_ksiegowy.registry.repository import ExpenseRepository, InvoiceRepository
from tests.helpers import InvoiceRow, save_invoice

DAY = date(2026, 5, 25)


@pytest.fixture(autouse=True)
def isolate(isolated_db, tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    for module in (expenses, invoices):
        monkeypatch.setattr(module, "DATA_DIR", root)
    return root


@pytest.fixture
def tools():
    assert build_schema().commands
    return mcp_server.tool_defs()


@pytest.fixture
def smtp(monkeypatch):
    for field, value in (
        ("host", "smtp.example.test"),
        ("username", "a@example.test"),
        ("password", "synthetic"),
        ("use_ssl", False),
    ):
        monkeypatch.setattr(settings.smtp, field, value)
    server = Mock()
    server.send_message.return_value = {}
    connection = Mock()
    connection.return_value = nullcontext(server)
    monkeypatch.setattr(mailer.smtplib, "SMTP", connection)
    return server


def test_b7_old_pdf_cannot_substitute_for_new_output(tmp_path, monkeypatch, smtp):
    docx = tmp_path / "doc.docx"
    docx.write_bytes(b"synthetic new document")
    docx.with_suffix(".pdf").write_bytes(b"%PDF-1.4 old document")
    row = InvoiceRow("A1/02/2025", date(2025, 2, 1), Decimal(100)).to_domain()
    InvoiceRepository().save(row.model_copy(update={"docx_path": str(docx)}))
    monkeypatch.setattr(pdf, "_find_soffice", lambda: "mock")
    monkeypatch.setattr(
        pdf.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="no output"),
    )
    args = {"number": row.number, "to": "buyer@example.test"}
    with pytest.raises(ConfirmationRequiredError) as approval:
        invoices.mail_invoice(**args)
    with pytest.raises(ExternalServiceError, match="nowego pliku"):
        invoices.mail_invoice(**args, confirm=approval.value.token)
    smtp.send_message.assert_not_called()


@pytest.fixture
def prepared(tmp_path, monkeypatch, smtp):
    docx = tmp_path / "doc.docx"
    docx.write_bytes(b"approved document")
    row = InvoiceRow("A1/02/2025", date(2025, 2, 1), Decimal(100)).to_domain()
    InvoiceRepository().save(row.model_copy(update={"docx_path": str(docx)}))
    args = {"number": row.number, "to": "buyer@example.test", "cc": ["copy@example.test"]}
    with pytest.raises(ConfirmationRequiredError) as approval:
        invoices.mail_invoice(**args)
    monkeypatch.setattr(invoices, "render_pdf", lambda source: b"converted " + source)
    return args, approval.value.token, docx


def test_b7_single_attempt_and_immutable_attachment(prepared, smtp, monkeypatch):
    args, token, docx = prepared
    real = invoices.send_invoice_email

    def replace_before_smtp(**kwargs):
        kwargs["pdf_path"].write_bytes(b"unapproved")
        return real(**kwargs)

    monkeypatch.setattr(invoices, "send_invoice_email", replace_before_smtp)

    def conversion(snapshot):
        docx.write_bytes(b"change during conversion")
        return b"converted " + snapshot

    monkeypatch.setattr(invoices, "render_pdf", conversion)
    result = invoices.mail_invoice(**args, confirm=token)
    assert result.accepted == [args["to"], *args["cc"]]
    message = smtp.send_message.call_args.args[0]
    assert (
        next(message.iter_attachments()).get_payload(decode=True) == b"converted approved document"
    )
    docx.write_bytes(b"approved document")
    with pytest.raises(ConfirmationRequiredError) as stale:
        invoices.mail_invoice(**args, confirm=token)
    assert stale.value.token != token and smtp.send_message.call_count == 1


def test_b7_reentrant_attempt_uses_one_consent(prepared, smtp, monkeypatch):
    args, token, _ = prepared

    def concurrent(snapshot):
        monkeypatch.setattr(invoices, "render_pdf", lambda data: b"new")
        invoices.mail_invoice(**args, confirm=token)
        return b"other"

    monkeypatch.setattr(invoices, "render_pdf", concurrent)
    with pytest.raises(ConflictError):
        invoices.mail_invoice(**args, confirm=token)
    assert smtp.send_message.call_count == 1


def test_b7_crash_preserves_evidence_and_consumes_consent(prepared, smtp):
    args, token, _ = prepared
    smtp.send_message.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError, match="interrupted"):
        invoices.mail_invoice(**args, confirm=token)
    record = last_detail("invoice.mail.attempt", args["number"])
    assert record["to"] == args["to"] and record["cc"] == args["cc"]
    assert record["docx_sha256"] == invoices.sha256_hex(b"approved document")
    assert record["pdf_sha256"] == invoices.sha256_hex(b"converted approved document")
    with pytest.raises(ConfirmationRequiredError) as retry:
        invoices.mail_invoice(**args, confirm=token)
    assert "wynik nieznany" in retry.value.summary["uwaga"]
    assert smtp.send_message.call_count == 1


def test_b7_explicit_data_refusal_is_definitive(prepared, smtp):
    args, token, _ = prepared
    smtp.send_message.side_effect = mailer.smtplib.SMTPDataError(554, b"rejected")
    with pytest.raises(ExternalServiceError, match="554"):
        invoices.mail_invoice(**args, confirm=token)
    assert last_detail("invoice.mail", args["number"])["status"] == "failed"


def test_b7_unknown_outcome_requires_new_consent(prepared, smtp):
    args, token, _ = prepared
    smtp.send_message.side_effect = TimeoutError("timeout")
    with pytest.raises(SubmissionUnknownError) as unknown:
        invoices.mail_invoice(**args, confirm=token)
    assert not unknown.value.retryable
    with pytest.raises(ConfirmationRequiredError) as retry:
        invoices.mail_invoice(**args, confirm=token)
    assert retry.value.token != token
    assert "uwaga" in retry.value.summary
    assert smtp.send_message.call_count == 1


def test_b8_partial_refusal_only_retries_failed_address(prepared, smtp):
    args, token, _ = prepared
    smtp.send_message.return_value = {"copy@example.test": (550, b"refused")}
    with pytest.raises(RecipientRefusalError) as partial:
        invoices.mail_invoice(**args, confirm=token)
    assert not partial.value.retryable
    details = partial.value.details
    assert details["accepted"] == ["buyer@example.test"]
    assert details["refused"] == {"copy@example.test": 550}
    assert last_detail("invoice.mail", args["number"]) == details
    with pytest.raises(ConflictError):
        invoices.mail_invoice(**args, confirm=token)
    retry = {"number": args["number"], "to": "copy@example.test"}
    with pytest.raises(ConfirmationRequiredError) as prompt:
        invoices.mail_invoice(**retry, confirm=token)
    smtp.send_message.return_value = {}
    result = invoices.mail_invoice(**retry, confirm=prompt.value.token)
    assert result.accepted == ["copy@example.test"]
    assert smtp.send_message.call_count == 2


def _scan(tmp_path, monkeypatch, values):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"synthetic")
    reader = Mock()
    reader.extract.side_effect = [
        ExtractedExpense(
            seller_name="Test",
            seller_nip="5260250274",
            document_number="TEST",
            issue_date=DAY,
            total_net=net,
            total_vat=vat,
            total_gross=net + vat,
            vat_rate=23,
        )
        for net, vat in values
    ]
    monkeypatch.setattr(expenses, "build_default_ocr", lambda: reader)
    return path


def test_b11_save_uses_exact_preview(tmp_path, monkeypatch):
    path = _scan(tmp_path, monkeypatch, [(100, 23), (200, 46)])
    preview = expenses.scan_expense(path)
    assert not preview.problems and not preview.saved and preview.expense.net == 100
    assert preview.preview_id
    saved = expenses.scan_expense(path, save=True, preview_id=preview.preview_id)
    assert saved.saved and ExpenseRepository().list()[0].total_net == 100
    path.write_bytes(b"changed")
    assert Path(saved.expense.file_path).read_bytes() == b"synthetic"
    with pytest.raises(ConflictError):
        expenses.scan_expense(path, save=True, preview_id=preview.preview_id)


@pytest.mark.parametrize("change", ["file", "preview", "expired", "other_path"])
def test_b11_changed_or_expired_preview_never_saved(tmp_path, monkeypatch, change):
    path = _scan(tmp_path, monkeypatch, [(100, 23)])
    preview = expenses.scan_expense(path)
    if change == "file":
        path.write_bytes(b"changed")
    elif change == "preview":
        (expenses.DATA_DIR / ".ocr-previews" / f"{preview.preview_id}.json").write_bytes(b"{}")
    elif change == "expired":
        monkeypatch.setattr(expenses, "time", SimpleNamespace(time=lambda: 10**10))
    else:
        path = path.rename(tmp_path / "second.pdf")
    with pytest.raises(ConflictError):
        expenses.scan_expense(path, save=True, preview_id=preview.preview_id)
    assert not ExpenseRepository().list()


def test_b11_cleanup_failure_does_not_report_committed_save_as_failed(tmp_path, monkeypatch):
    path = _scan(tmp_path, monkeypatch, [(100, 23)])
    token = expenses.scan_expense(path).preview_id
    unlink = Path.unlink

    def locked_preview(item, **kwargs):
        if item.name == f"{token}.json":
            raise PermissionError
        unlink(item, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_preview)
    assert expenses.scan_expense(path, save=True, preview_id=token).saved
    with pytest.raises(InvalidInputError):
        expenses.scan_expense(path, save=True, preview_id=token)
    assert len(ExpenseRepository().list()) == 1


def test_b11_mcp_preview_is_required(tmp_path, monkeypatch, tools):
    path = _scan(tmp_path, monkeypatch, [(100, 23)])
    params = {"file": str(path)}
    missing = mcp_server.call(tools, "expense_scan", {**params, "save": True})
    assert not missing["ok"]
    preview = mcp_server.call(tools, "expense_scan", params)["data"]
    saved = mcp_server.call(
        tools, "expense_scan", {**params, "save": True, "preview_id": preview["preview_id"]}
    )
    assert saved["data"]["saved"] and saved["data"]["expense"]["net"] == preview["expense"]["net"]


def test_b11_zero_vat_requires_consistent_rate(tmp_path, monkeypatch):
    path = _scan(tmp_path, monkeypatch, [(100, 0)])
    result = expenses.scan_expense(path)
    assert result.preview_id is None and result.problems
    with pytest.raises(InvalidInputError):
        expenses.scan_expense(path, save=True)
    assert not ExpenseRepository().list()


@pytest.mark.parametrize("tool", ["expense_list", "invoice_list"])
def test_b12_month_without_year_is_rejected(tools, tool):
    for month in (5, 6):
        day = DAY.replace(month=month)
        name = f"A1/{month:02}/2026"
        save_invoice(InvoiceRow(name, day, Decimal(100)))
        expenses.add_expense(
            expenses.AddExpenseInput(
                seller_name="Test",
                seller_nip="5260250274",
                document_number=name,
                issue_date=day,
                net=Decimal(100),
                vat=Decimal(23),
            )
        )
    period = mcp_server.call(tools, tool, {"year": 2026, "month": 5})
    unscoped = mcp_server.call(tools, tool, {"month": 5})
    assert period["data"]["count"] == 1
    assert not unscoped["ok"] and unscoped["error"]["code"] == "INVALID_INPUT"
