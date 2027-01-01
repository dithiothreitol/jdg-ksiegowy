"""Regresje kontroli integralności JPK i odtwarzania kopii."""

import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet, InvalidToken
from lxml import etree

from jdg_ksiegowy import backup
from jdg_ksiegowy.app import expenses, invoices, jpk, ksef, system
from jdg_ksiegowy.app.confirm import sha256_hex
from jdg_ksiegowy.app.errors import ConflictError
from jdg_ksiegowy.backup import verify_or_restore
from jdg_ksiegowy.cli import mcp_server
from jdg_ksiegowy.cli.main import build_schema
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.registry.db import init_db
from jdg_ksiegowy.registry.repository import ExpenseRepository, FilingRepository
from jdg_ksiegowy.tax.jpk import generate_jpk_v7m
from jdg_ksiegowy.tax.vat_period import VatLedger
from tests.helpers import InvoiceRow, save_invoice
from tests.test_app_ksef_jpk import _meta, _purchase_xml, _xml_hash

DAY = date(2026, 5, 25)
NUMBER = "A1/05/2026"


@pytest.fixture(autouse=True)
def isolate(isolated_db, tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    for module in (invoices, ksef, system, jpk):
        monkeypatch.setattr(module, "DATA_DIR", root)
    monkeypatch.setattr(settings.mf, "env", "test")
    monkeypatch.setattr(settings, "backup_documents_dir", "")
    monkeypatch.setattr(settings, "backup_key", Fernet.generate_key().decode())
    return root


@pytest.fixture
def tools():
    assert build_schema().commands
    return mcp_server.tool_defs()


def _accept(path, env="test", purpose=1):
    repo = FilingRepository()
    filing = repo.create(
        form="JPK_V7M",
        year=2026,
        month=5,
        purpose=purpose,
        env=env,
        file_path=str(path),
        sha256=sha256_hex(path.read_bytes()),
    )
    return repo.update(filing.id, status="accepted")


def _surplus(path, amount, correction=0):
    path.write_text(
        generate_jpk_v7m([], 5, 2026, correction=correction, carry_forward=Decimal(amount)),
        encoding="utf-8",
    )
    return path


def test_b1_newer_test_filing_does_not_change_prod_carry(tmp_path, monkeypatch):
    for env, net, vat in (("prod", "108.70", "25"), ("test", "4108.70", "945")):
        # Wyłącznie lokalny wybór etykiety, bez wywoływania bramki MF.
        monkeypatch.setattr(settings.mf, "env", env)
        expenses.add_expense(
            expenses.AddExpenseInput(
                seller_name="Test",
                seller_nip="5260250274",
                document_number=env,
                issue_date=DAY,
                net=Decimal(net),
                vat=Decimal(vat),
            )
        )
        result = jpk.build_v7m(2026, 5)
        assert result.xsd_valid
        path = tmp_path / f"{env}.xml"
        path.write_bytes(Path(result.file_path).read_bytes())
        _accept(path, env=env)
        assert VatLedger.load().carry_forward((2026, 6)) == (25 if env == "prod" else 970)
    monkeypatch.setattr(settings.mf, "env", "prod")
    june = jpk.build_v7m(2026, 6)
    assert june.xsd_valid and june.vat_carry_forward == 25
    assert Decimal(etree.parse(june.file_path).findtext(".//{*}P_39")) == 25


def test_b2_rebuild_preserves_accepted_xml():
    expenses.add_expense(
        expenses.AddExpenseInput(
            seller_name="Test",
            seller_nip="5260250274",
            document_number="TEST",
            issue_date=DAY,
            net=Decimal(100),
            vat=Decimal(23),
        )
    )
    original = jpk.build_v7m(2026, 5)
    assert original.xsd_valid and original.vat_surplus == 23
    path = Path(original.file_path)
    accepted = _accept(path)
    assert VatLedger.load().carry_forward((2026, 6)) == 23
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    rebuilt = jpk.build_v7m(2026, 5)
    assert rebuilt.file_path != str(path) and sha256_hex(path.read_bytes()) == accepted.sha256
    assert VatLedger.load().carry_forward((2026, 6)) == 23


def test_b2_missing_or_modified_correction_stops_carry(tmp_path):
    _accept(_surplus(tmp_path / "first.xml", 25))
    path = _surplus(tmp_path / "correction.xml", 75, correction=1)
    _accept(path, purpose=2)
    assert VatLedger.load().carry_forward((2026, 6)) == 75
    path.rename(tmp_path / "moved.xml")
    with pytest.raises(ConflictError):
        VatLedger.load().carry_forward((2026, 6))
    _surplus(path, 125)
    with pytest.raises(ConflictError, match="SHA-256"):
        VatLedger.load().carry_forward((2026, 6))


def test_b3_mcp_blocks_seller_before_download(monkeypatch, tools):
    client = Mock()
    monkeypatch.setattr(ksef, "configured_client", client)
    result = mcp_server.call(
        tools,
        "ksef_inbox",
        {
            "role": "seller",
            "year": 2026,
            "month": 5,
            "save": True,
        },
    )
    assert not result["ok"] and result["error"]["code"] == "INVALID_INPUT"
    client.assert_not_called()
    assert ExpenseRepository().list() == []


def test_b4_manual_add_cannot_replace_imported_expense(monkeypatch):
    client = Mock(env="test", nip=settings.seller.nip)
    xml = _purchase_xml()
    client.query_metadata.return_value = [_meta(invoice_hash=_xml_hash(xml))]
    client.download_invoice_xml.return_value = xml
    monkeypatch.setattr(ksef, "configured_client", lambda: client)
    assert ksef.inbox(DAY, DAY, save=True).saved_count == 1
    (old,) = ExpenseRepository().list()
    with pytest.raises(ConflictError):
        expenses.add_expense(
            expenses.AddExpenseInput(
                seller_name="Test",
                seller_nip=old.seller_nip,
                document_number=old.document_number,
                issue_date=DAY,
                net=Decimal(10),
                vat=Decimal(0),
            )
        )
    assert ExpenseRepository().list() == [old]
    assert Path(old.file_path).read_bytes() == xml


def _read_backup(result, dest):
    blob = Path(result.path).read_bytes()
    verify_or_restore(blob, Fernet(settings.backup_key.encode()), dest)
    with closing(sqlite3.connect(dest / "jdg_ksiegowy.db")) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return db.execute("SELECT xml_path FROM invoices").fetchone()[0]


def test_b9_no_publication_or_retention_on_missing_or_changed_document(tmp_path):
    invoice = invoices.store_new(InvoiceRow(NUMBER, DAY, Decimal(100)).to_domain())
    xml = Path(invoice.xml_path)
    out = tmp_path / "out"
    first = system.backup(output_dir=out)
    xml.rename(tmp_path / "displaced.xml")
    with pytest.raises(ConflictError, match="Brak dokumentu"):
        system.backup(output_dir=out, keep_days=1, keep_monthly=0)
    xml.write_bytes(b"<changed/>")
    with pytest.raises(ConflictError, match="skrót"):
        system.backup(output_dir=out, keep_days=1, keep_monthly=0)
    assert list(out.iterdir()) == [Path(first.path)]


def test_b9_restored_paths_point_to_new_location(tmp_path, isolate):
    invoice = invoices.store_new(InvoiceRow(NUMBER, DAY, Decimal(100)).to_domain())
    result = system.backup(output_dir=tmp_path / "out")
    restored = tmp_path / "restored"
    saved_path = Path(_read_backup(result, restored))
    source = Path(invoice.xml_path)
    assert result.verified and saved_path == restored / source.relative_to(isolate)
    assert saved_path.read_bytes() == source.read_bytes()
    with pytest.raises(ConflictError):
        _read_backup(result, restored)


def test_b9_restore_command_recovers_all_document_links(tmp_path, isolate, monkeypatch):
    invoice = invoices.store_new(InvoiceRow(NUMBER, DAY, Decimal(100)).to_domain())
    proof = isolate / "expenses_xml" / "receipt.xml"
    proof.parent.mkdir()
    proof.write_bytes(_purchase_xml())
    expenses.add_expense(
        expenses.AddExpenseInput(
            seller_name="Test",
            seller_nip="5261040567",
            document_number="FV/2026/05/123",
            issue_date=DAY,
            net=Decimal("147.06"),
            vat=Decimal("33.82"),
            file_path=str(proof),
        )
    )
    upo = isolate / "upo"
    upo.mkdir()
    purchase_receipt, filing_receipt = upo / "ksef.xml", upo / "jpk.xml"
    purchase_receipt.write_bytes(b"<KSeF/>")
    filing_receipt.write_bytes(b"<MF/>")
    declared = Path(jpk.build_v7m(2026, 5).file_path)
    repo = FilingRepository()
    filing = repo.create(
        form="JPK_V7M",
        year=2026,
        month=5,
        purpose=1,
        env="test",
        file_path=str(declared),
        sha256=sha256_hex(declared.read_bytes()),
    )
    repo.update(filing.id, status="accepted", upo_path=str(filing_receipt))
    with closing(sqlite3.connect(system._db_file())) as db, db:
        db.execute("UPDATE invoices SET ksef_upo_path = ?", (str(purchase_receipt),))
    sources = (
        Path(invoice.xml_path),
        Path(invoice.docx_path),
        purchase_receipt,
        declared,
        filing_receipt,
        proof,
    )
    expected = [file.read_bytes() for file in sources]
    archive = system.backup(output_dir=tmp_path / "out")
    isolate.rename(tmp_path / "offline")
    dest = tmp_path / "restore" / "data"
    monkeypatch.setattr(sys, "argv", ["restore", archive.path, str(dest)])
    backup.main()
    with closing(sqlite3.connect(dest / backup.DB)) as db:
        paths = db.execute("SELECT xml_path, docx_path, ksef_upo_path FROM invoices").fetchone()
        paths += db.execute("SELECT file_path, upo_path FROM filings").fetchone()
        paths += db.execute("SELECT file_path FROM expenses").fetchone()
    assert all(Path(path).is_relative_to(dest) for path in paths)
    assert [Path(path).read_bytes() for path in paths] == expected


def test_b9_external_evidence_requires_explicit_directory(tmp_path):
    path = tmp_path / "external" / "may.xml"
    path.parent.mkdir()
    _accept(_surplus(path, 20))
    settings_backup = tmp_path / "out"
    with pytest.raises(ConflictError, match="poza katalogami"):
        system.backup(output_dir=settings_backup)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "backup_documents_dir", str(path.parent))
        result = system.backup(output_dir=settings_backup)
    dest = tmp_path / "restored"
    verify_or_restore(Path(result.path).read_bytes(), Fernet(settings.backup_key.encode()), dest)
    with closing(sqlite3.connect(dest / "jdg_ksiegowy.db")) as db:
        copy = Path(db.execute("SELECT file_path FROM filings").fetchone()[0])
        assert copy.is_relative_to(dest / "attachments")
        assert copy.read_bytes() == path.read_bytes()


def test_missing_database_does_not_create_empty_replacement(isolated_db, tmp_path):
    with pytest.raises(ConflictError, match="Brak bazy"):
        system.backup(output_dir=tmp_path / "out")
    assert not isolated_db.exists() and not (tmp_path / "out").exists()


def test_b10_two_backups_in_same_second_are_distinct(tmp_path, monkeypatch):
    init_db()
    monkeypatch.setattr(system, "datetime", SimpleNamespace(now=lambda: datetime(2026, 6, 1, 1)))
    first = system.backup(output_dir=tmp_path / "out")
    before = Path(first.path).read_bytes()
    save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
    second = system.backup(output_dir=tmp_path / "out")
    assert first.path != second.path and first.verified and second.verified
    assert Path(first.path).read_bytes() == before
    assert len(list((tmp_path / "out").glob(system.BACKUP_GLOB))) == 2


def test_b10_parallel_publication_and_failed_restore(tmp_path):
    init_db()
    out = tmp_path / "out"
    with ThreadPoolExecutor(max_workers=2) as pool:
        copies = list(pool.map(lambda _: system.backup(output_dir=out), range(2)))
    assert len({c.path for c in copies}) == 2
    for copy in copies:
        blob = Path(copy.path).read_bytes()
        target = tmp_path / "failed"
        with pytest.raises(InvalidToken):
            verify_or_restore(blob[:-10], Fernet(settings.backup_key.encode()), target)
        assert not target.exists()


def test_b13_backup_declares_destructive_retention(tools, tmp_path):
    init_db()
    folder = tmp_path / "retention"
    folder.mkdir()
    old = folder / "jdg_backup_20200101_010000.tar.gz.fernet"
    old.write_bytes(b"synthetic old archive")
    unrelated = folder / "jdg_backup_manual.tar.gz.fernet"
    unrelated.write_bytes(b"manual")
    assert tools["backup"].tool.annotations.destructive_hint is True
    result = mcp_server.call(
        tools,
        "backup",
        {
            "output_dir": str(folder),
            "keep_days": 1,
            "keep_monthly": 1,
        },
    )
    assert result["ok"] and old.name in result["data"]["removed"] and not old.exists()
    assert unrelated.exists()


def test_b14_vat_history_scanned_at_most_once():
    class Counted(list):
        visited = 0

        def __iter__(self):
            for item in super().__iter__():
                self.visited += 1
                yield item

    sample = InvoiceRow(NUMBER, date(2016, 1, 1), Decimal(100)).to_domain()
    history = Counted([sample] * 10_000)
    ledger = VatLedger(invoices=history, expenses=[], declared={})
    assert ledger.carry_forward((2026, 1)) == 0

    assert history.visited == 10_000
    history.visited = 0
    ledger.declared[(2025, 12)] = Decimal(10)
    assert ledger.carry_forward((2026, 1)) == 10 and history.visited == 0


def test_b17_copy_of_main_sqlite_file_omits_committed_invoice(isolated_db, tmp_path):
    init_db()
    copied = tmp_path / "copied.db"
    with closing(sqlite3.connect(isolated_db)) as current:
        assert current.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert current.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        save_invoice(InvoiceRow(NUMBER, DAY, Decimal(100)))
        assert current.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1
        shutil.copyfile(isolated_db, copied)
        with closing(sqlite3.connect(copied)) as restored:
            assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert restored.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
        snapshot = system.backup(output_dir=tmp_path / "out")
        dest = tmp_path / "restore"
        _read_backup(snapshot, dest)
        with closing(sqlite3.connect(dest / "jdg_ksiegowy.db")) as restored:
            assert restored.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1


def test_b18_compose_backup_default_target_is_mounted(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "backup_dir", "")
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    home = tmp_path / "home" / "node"
    monkeypatch.setattr(Path, "home", lambda: home)
    compose = (Path(__file__).parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    target = system._backup_dir().relative_to(home).as_posix()
    assert f"./backups:/home/node/{target}" in compose.split("  openclaw:")[0]
