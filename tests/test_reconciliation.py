"""Regresje importu, rozliczeń i uzgodnienia danych sprzed migracji 0007."""

import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, event, inspect, text

from jdg_ksiegowy.app import contracts, expenses, invoices, jpk, ksef, system, tax
from jdg_ksiegowy.app.errors import ConflictError
from jdg_ksiegowy.backup import DB, verify_or_restore
from jdg_ksiegowy.cli import mcp_server
from jdg_ksiegowy.cli.main import build_schema
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.registry import db, review
from jdg_ksiegowy.registry.db import init_db
from jdg_ksiegowy.registry.repository import ExpenseRepository, InvoiceRepository
from jdg_ksiegowy.status.dashboard import Dashboard, ReminderLevel
from jdg_ksiegowy.tax.vat_period import VatLedger
from tests.helpers import InvoiceRow, save_invoice
from tests.test_app_ksef_jpk import _meta, _purchase_xml, _xml_hash

DAY = date(2026, 5, 25)
NOW = date(2026, 6, 8)
NUMBER = "A1/05/2026"


@pytest.fixture(autouse=True)
def isolate(isolated_db, tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    for module in (invoices, ksef, system, jpk):
        monkeypatch.setattr(module, "DATA_DIR", root)
    monkeypatch.setattr(settings.mf, "env", "test")
    monkeypatch.setattr(settings, "backup_key", Fernet.generate_key().decode())
    return root


@pytest.fixture
def tools():
    assert build_schema().commands
    return mcp_server.tool_defs()


@pytest.fixture
def inbox(monkeypatch):
    client = Mock(env="test", nip=settings.seller.nip)
    xml = _purchase_xml()
    client.query_metadata.return_value = [_meta(invoice_hash=_xml_hash(xml))]
    client.download_invoice_xml.return_value = xml
    monkeypatch.setattr(ksef, "configured_client", lambda: client)
    return client


def _csv(tmp_path, amount, description):
    path = tmp_path / "payments.csv"
    path.write_text(f"date,amount,description\n{DAY},{amount},{description}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("amount", ["0.01", "122.99", "123.01", "123.001"])
def test_b5_partial_or_excess_transfer_never_closes_invoice(tmp_path, amount):
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    result = contracts.import_bank_csv(_csv(tmp_path, amount, NUMBER), auto_mark=True)
    assert not result.matched and result.unmatched_bank_rows == 1
    assert InvoiceRepository().get(NUMBER).paid_at is None


def test_b5_same_statement_cannot_pay_another_invoice(tmp_path):
    for number in [NUMBER, "A2/05/2026"]:
        save_invoice(InvoiceRow(number, DAY, Decimal(100)))
    path = _csv(tmp_path, "123.00", NUMBER)
    preview = contracts.import_bank_csv(path)
    assert not preview.matched[0].marked_paid
    assert contracts.import_bank_csv(path, auto_mark=True).matched[0].invoice == NUMBER
    assert not contracts.import_bank_csv(path, auto_mark=True).matched
    assert sum(bool(row.paid_at) for row in InvoiceRepository().list()) == 1


def test_b5_unreferenced_renamed_export_cannot_be_reused(tmp_path):
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    path = _csv(tmp_path, "123", "Przelew od firmy")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: contracts.import_bank_csv(path, auto_mark=True), range(2))
        )
    assert sum(len(result.matched) for result in results) == 1
    save_invoice(InvoiceRow("A2/05/2026", DAY, Decimal(100)))
    second = tmp_path / "next.csv"
    second.write_text(
        f"date,amount,description\n{DAY},123.00,PRZELEW  OD FIRMY\n", encoding="utf-8"
    )
    assert not contracts.import_bank_csv(second, auto_mark=True).matched
    with db.get_engine().connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM bank_matches")) == 1


@pytest.mark.parametrize("description", ["wpłata", "A99/05/2026", "A1/05/2026 A2/05/2026"])
def test_b5_ambiguous_or_unknown_reference_requires_review(tmp_path, description):
    for number in [NUMBER, "A2/05/2026"]:
        save_invoice(InvoiceRow(number, DAY, Decimal(100)))
    result = contracts.import_bank_csv(_csv(tmp_path, "123", description), auto_mark=True)
    assert not result.matched and len(result.unmatched_invoices) == 2


@pytest.mark.parametrize("description", ["FV-99", "A99/05/2026", "Faktura 42", "rata"])
def test_b5_other_reference_cannot_fall_back_to_single_invoice(tmp_path, description):
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    result = contracts.import_bank_csv(_csv(tmp_path, "123", description), auto_mark=True)
    assert not result.matched
    assert InvoiceRepository().get(NUMBER).paid_at is None


def test_b5_duplicate_bank_key_in_changed_export_and_foreign_currency(tmp_path):
    for number in [NUMBER, "A2/05/2026"]:
        save_invoice(InvoiceRow(number, DAY, Decimal(100)))
    path = tmp_path / "mbank.csv"

    def run(title, currency):
        path.write_text(
            "#Data operacji;Opis operacji;Tytuł;Kwota;Waluta;ID operacji\n"
            f"{DAY};Przelew;{title};123,00;{currency};tx-99\n",
            encoding="utf-8",
        )
        return contracts.import_bank_csv(path, auto_mark=True)

    assert not run(NUMBER, "EUR").matched
    assert run(NUMBER, "PLN").matched[0].invoice == NUMBER
    assert not run("A2/05/2026", "PLN").matched


def test_b6_health_alone_leaves_social_reminder(monkeypatch):
    monkeypatch.setattr(settings.seller, "zus_social_mode", "full")
    due = tax.zus(5, 2026)
    tax.record_payment("zus_health", 2026, 5, due.total, NOW)

    def reminder():
        return next(i for i in Dashboard(today=NOW).snapshot().reminders if i.key == "zus-2026-05")

    assert reminder().amount == due.social > 0
    assert reminder().level != ReminderLevel.PAID
    tax.record_payment("zus_social", 2026, 5, due.social, NOW)
    assert reminder().level == ReminderLevel.PAID


def test_b6_mcp_subcent_payment_rejected(tools):
    result = mcp_server.call(
        tools,
        "tax_pay",
        {
            "year": 2026,
            "month": 5,
            "kind": "vat",
            "amount": "0.004",
            "paid_on": str(NOW),
        },
    )
    assert not result["ok"] and result["error"]["code"] == "INVALID_INPUT"
    assert not tax.list_payments(2026).payments


def test_b6_vat_payment_does_not_confirm_filing():
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    tax.record_payment("vat", 2026, 5, Decimal(23), NOW)
    reminder = next(
        i for i in Dashboard(today=NOW).snapshot().reminders if i.key == "vat_jpk-2026-05"
    )
    assert reminder.amount == 0 and reminder.label.startswith("JPK")
    assert reminder.level != ReminderLevel.PAID


def test_b19_concurrent_payment_is_one_period_total():
    init_db()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(
            pool.map(
                lambda _: tax.record_payment("zus_social", 2026, 5, Decimal(100), NOW), range(2)
            )
        )
    assert len(tax.list_payments(2026).payments) == 1
    assert tax.pit28(2026).annual_deductions == 100
    tax.record_payment("zus_social", 2026, 5, Decimal("151.37"), NOW)
    assert tax.pit28(2026).annual_deductions == Decimal("151.37")


def test_b19_legacy_duplicates_stop_migration_without_changes(isolated_db, tmp_path):
    engine = db.get_engine()
    db.upgrade(engine, "0006")
    with engine.begin() as conn:
        for amount in (10000, 12100):
            conn.execute(
                text(
                    "INSERT INTO tax_payments (type,year,month,amount,due_date,paid) "
                    "VALUES ('zus_social',2026,5,:value,'2026-06-20',1)"
                ),
                {"value": amount},
            )
    before = review.report(isolated_db)
    assert system.backup(output_dir=tmp_path / "out").verified
    assert [r["amount_grosze"] for r in before["duplicate_payments"]] == [10000, 12100]
    with pytest.raises(ConflictError, match="0007"):
        init_db()
    assert review.report(isolated_db) == before
    assert "bank_matches" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0006"


@pytest.fixture
def duplicated(isolated_db):
    engine = db.get_engine()
    db.upgrade(engine, "0006")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tax_payments (type, year, month, amount, due_date, paid, paid_at) "
                "VALUES ('vat', 2026, :month, :amount, '2026-06-25', 1, '2026-06-12 10:00:00')"
            ),
            [{"month": m, "amount": a} for m, a in [(5, 2300), (5, 2000), (4, 1000)]],
        )
    return isolated_db


def test_0007_rehearsal_on_restored_copy(duplicated, tmp_path, monkeypatch, capsys):
    original = review.report(duplicated)
    assert original["schema_version"] == "0006" and not original["reconciled"]
    archive = system.backup(output_dir=tmp_path / "out")
    dest = tmp_path / "restore" / "data"
    verify_or_restore(Path(archive.path).read_bytes(), Fernet(settings.backup_key.encode()), dest)
    copy = dest / DB
    kept, discarded = review.report(copy)["duplicate_payments"]
    assert kept["group_token"] == discarded["group_token"]
    with pytest.raises(ValueError):
        review.keep_payment(duplicated, kept["id"], kept["group_token"])

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["review", str(copy), *args])
        review.main()

    with pytest.raises(SystemExit) as blocked:
        cli("--check")
    assert blocked.value.code == 1
    capsys.readouterr()
    cli("--keep-payment", str(kept["id"]), kept["group_token"])
    assert not json.loads(capsys.readouterr().out)["duplicate_payments"]
    with pytest.raises(ValueError):
        review.keep_payment(copy, kept["id"], kept["group_token"])
    engine = create_engine(f"sqlite:///{copy}")
    try:
        db.upgrade(engine)
    finally:
        engine.dispose()
    cli("--check")
    assert json.loads(capsys.readouterr().out)["reconciled"]
    with closing(sqlite3.connect(copy)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT month, amount FROM tax_payments ORDER BY month").fetchall() == [
            (4, 1000),
            (5, 2300),
        ]
        detail = conn.execute(
            "SELECT detail FROM audit_log WHERE action='tax.reconcile_duplicates'"
        ).fetchone()[0]
        assert json.loads(detail) == {"kept_id": kept["id"], "originals": [kept, discarded]}
    assert review.report(duplicated) == original


def test_0007_stale_review_and_unrelated_payment_cannot_remove_duplicates(duplicated):
    first, other = review.report(duplicated)["duplicate_payments"]
    with pytest.raises(ValueError):
        review.keep_payment(duplicated, 3, first["group_token"])
    with closing(sqlite3.connect(duplicated)) as conn, conn:
        conn.execute("UPDATE tax_payments SET amount = 2200 WHERE id = ?", (other["id"],))
    with pytest.raises(ValueError):
        review.keep_payment(duplicated, first["id"], first["group_token"])
    assert len(review.report(duplicated)["duplicate_payments"]) == 2


def test_0007_reconcile_and_log_roll_back_together(duplicated):
    with closing(sqlite3.connect(duplicated)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER blocked BEFORE DELETE ON tax_payments "
            "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
    before = review.report(duplicated)
    first = before["duplicate_payments"][0]
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        review.keep_payment(duplicated, first["id"], first["group_token"])
    assert review.report(duplicated) == before
    with closing(sqlite3.connect(duplicated)) as conn:
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == (0,)


def test_0007_ddl_failure_rolls_back_and_can_be_retried():
    engine = db.get_engine()
    db.upgrade(engine, "0006")

    def interrupt(conn, cursor, statement, params, context, many):
        if "CREATE TABLE bank_matches" in statement:
            raise RuntimeError("interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            init_db()
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as conn:
        assert conn.scalar(text("PRAGMA foreign_keys")) == 1
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0006"
        assert "ksef_env" not in {c["name"] for c in inspect(conn).get_columns("expenses")}
        assert "uq_tax_payment_period" not in {
            i["name"] for i in inspect(conn).get_indexes("tax_payments")
        }
    init_db()
    assert "bank_matches" in inspect(engine).get_table_names()


def test_0008_preserves_legacy_requests_and_retries_after_interrupted_upgrade():
    from sqlalchemy.exc import IntegrityError

    engine = db.get_engine()
    db.upgrade(engine, "0007")
    insert = (
        "INSERT INTO filings (form, year, purpose, file_path, sha256, env, status, "
        "created_at) VALUES ('JPK_EWP',2026,0,'file','digest','test','accepted',CURRENT_TIMESTAMP)"
    )
    with engine.begin() as conn:
        conn.execute(text(insert))

    def interrupt(conn, cursor, statement, params, context, many):
        if "CREATE UNIQUE INDEX uq_ewp_request" in statement:
            raise RuntimeError("interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            init_db()
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0007"
        assert "request_id" not in {c["name"] for c in inspect(conn).get_columns("filings")}
    init_db()
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0008"
        assert tuple(conn.execute(text("SELECT request_id, status FROM filings")).one()) == (
            None,
            "accepted",
        )
        for _ in range(2):
            conn.execute(text(insert))
        conn.execute(text("UPDATE filings SET request_id='CASE-A' WHERE id=2"))
        with pytest.raises(IntegrityError):
            conn.execute(text("UPDATE filings SET request_id='CASE-A' WHERE id=3"))
        conn.execute(text("UPDATE filings SET request_id='CASE-B' WHERE id=3"))


def test_b20_separate_imports_and_production_jpk(inbox, monkeypatch):
    assert ksef.inbox(DAY, DAY, save=True).saved_count == 1
    assert VatLedger.load().settlement((2026, 5)).nadwyzka == 34
    monkeypatch.setattr(settings.mf, "env", "prod")
    assert VatLedger.load().settlement((2026, 5)).nadwyzka == 0
    assert jpk.build_v7m(2026, 5).vat_surplus == 0
    monkeypatch.setattr(settings.ksef, "env", "prod")
    assert expenses.list_expenses().count == 0
    inbox.env = "prod"
    assert ksef.inbox(DAY, DAY, save=True).saved_count == 1
    assert ksef.inbox(DAY, DAY, save=True).saved_count == 0
    assert expenses.list_expenses().expenses[0].ksef_env == "prod"
    assert jpk.build_v7m(2026, 5).vat_surplus == 34
    (test,) = ExpenseRepository().list(env="test")
    (prod,) = ExpenseRepository().list(env="prod")
    assert test.file_path != prod.file_path and test.id != prod.id
    assert (test.ksef_env, prod.ksef_env) == ("test", "prod")
    assert ExpenseRepository().list(env="demo") == []


def test_b20_unknown_origin_blocks_until_explicit_assignment(isolated_db, monkeypatch):
    engine = db.get_engine()
    db.upgrade(engine, "0006")
    number = _meta().ksef_number
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO expenses (id,seller_name,seller_nip,document_number,"
                "issue_date,receive_date,total_net,total_vat,total_gross,vat_deduction_pct,"
                "reverse_charge,ksef_number) VALUES ('old','Test','5261040567','FV/1',"
                "'2026-05-01','2026-05-02',10000,2300,12300,10000,0,:number)"
            ),
            {"number": number},
        )
    assert review.report(isolated_db)["unknown_expenses"][0]["id"] == "old"
    with pytest.raises(ValueError, match="0007"):
        review.assign(isolated_db, "old", number, "test")
    monkeypatch.setattr(settings.mf, "env", "prod")
    with pytest.raises(ConflictError, match="środowisko"):
        jpk.build_v7m(2026, 5)
    with pytest.raises(ValueError):
        review.assign(isolated_db, "old", "wrong", "prod")
    review.assign(isolated_db, "old", number, "test")
    with pytest.raises(ValueError):
        review.assign(isolated_db, "old", number, "prod")
    assert review.report(isolated_db)["reconciled"]
    assert jpk.build_v7m(2026, 5).vat_surplus == 0
    assert VatLedger.load(env="test").settlement((2026, 5)).nadwyzka == 23
