"""Podsumowania zgody: porownanie z poprzednim okresem i z rejestrem przed wysylka."""

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree
from rich.console import Console

from jdg_ksiegowy.app import invoices as invoices_app
from jdg_ksiegowy.app import jpk as jpk_app
from jdg_ksiegowy.app import ksef as ksef_app
from jdg_ksiegowy.app.confirm import sha256_hex
from jdg_ksiegowy.app.errors import ConfirmationRequiredError, ConflictError, InvalidInputError
from jdg_ksiegowy.cli.output import _summary_panel
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.registry.db import FilingRecord, get_session
from jdg_ksiegowy.registry.repository import FilingRepository, SubmissionConflictError
from jdg_ksiegowy.tax.jpk import V7mScope, generate_jpk_v7m
from jdg_ksiegowy.tax.vat_period import VatLedger
from tests.helpers import InvoiceRow, save_invoice


@pytest.fixture(autouse=True)
def _setup(isolated_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.mf, "env", "test")
    monkeypatch.setattr(settings.mf, "pesel", "44051401458")
    monkeypatch.setattr(settings.ksef, "env", "test")
    monkeypatch.setattr(settings.ksef, "nip", "1234567890")
    for module in (invoices_app, jpk_app):
        monkeypatch.setattr(module, "DATA_DIR", tmp_path / "data")


def _summary(action, *args) -> dict:
    """Pierwsza faza czynnosci nieodwracalnej: podsumowanie bez wysylki."""
    with pytest.raises(ConfirmationRequiredError) as exc:
        action(*args)
    return exc.value.summary


# --- JPK_V7M ---------------------------------------------------------------------------


def _sale(number: str, day: date, net: str) -> None:
    save_invoice(InvoiceRow(number=number, issue_date=day, total_net=Decimal(net)))


def _accept(built: jpk_app.JpkBuildResult, env: str = "test") -> None:
    """Zapisz zbudowany plik jako deklaracje przyjeta przez MF."""
    repo = FilingRepository()
    filing = repo.create(
        form=built.form,
        year=built.year,
        month=built.month,
        purpose=built.purpose,
        file_path=built.file_path,
        sha256=sha256_hex(Path(built.file_path).read_bytes()),
        env=env,
    )
    repo.update(filing.id, status="accepted")


def _submit_summary(built: jpk_app.JpkBuildResult) -> dict:
    assert built.xsd_valid, built.xsd_errors
    return _summary(jpk_app.submit, Path(built.file_path))


def _history(path, status, code, reference, **changes):
    fields = dict(
        form="JPK_V7M",
        year=2026,
        month=10,
        purpose=1,
        env="test",
        file_path=str(path),
        sha256=sha256_hex(path.read_bytes()),
        status=status,
        status_code=code,
        reference_number=reference,
    )
    with get_session() as session:
        row = FilingRecord(**(fields | changes))
        session.add(row)
        session.commit()
        return row.id


@pytest.mark.parametrize(("status", "code"), [("rejected", 407), ("submitted", 411)])
def test_identical_duplicate_allows_only_a_new_correction(status, code):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    original = _history(path, "accepted", 200, "ORIG")
    duplicate = _history(path, status, code, "DUP")
    correction = jpk_app.build_v7m(2026, 10, correction=True, reason="Korekta")
    summary = _submit_summary(correction)
    assert summary["duplikaty"] == [
        {
            "id": duplicate,
            "referencja": "DUP",
            "przyjęte_id": original,
            "przyjęta_referencja": "ORIG",
        }
    ]
    assert jpk_app.status(reference="DUP")[0].duplicate_of == original
    with pytest.raises(ConflictError):
        jpk_app.submit(path)
    repo = FilingRepository()
    fields = dict(
        form="JPK_V7M", year=2026, month=10, purpose=2, env="test", file_path=correction.file_path
    )
    with pytest.raises(SubmissionConflictError):
        repo.create(**fields, sha256=sha256_hex(path.read_bytes()))
    repo.create(**fields, sha256=sha256_hex(Path(correction.file_path).read_bytes()))
    assert repo.get_by_reference("DUP").status == status


@pytest.mark.parametrize(
    "case",
    [
        "different_xml",
        "other_env",
        "missing",
        "damaged",
        "ambiguous",
        "same_ref",
        "no_ref",
        "no_code",
        "pending",
    ],
)
def test_duplicate_without_unique_matching_evidence_still_blocks_correction(case, tmp_path):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    copy = tmp_path / "duplicate.xml"
    copy.write_bytes(path.read_bytes() + (b" " if case == "different_xml" else b""))
    _history(
        path,
        "accepted",
        None if case == "no_code" else 200,
        "ORIG",
        env="prod" if case == "other_env" else "test",
    )
    if case == "ambiguous":
        _history(path, "accepted", 200, "SECOND")
    reference = {"same_ref": "ORIG", "no_ref": None}.get(case, "DUP")
    _history(copy, "submitted", 120 if case == "pending" else 411, reference)
    if case == "missing":
        copy.unlink()
    if case == "damaged":
        copy.write_bytes(b"edited")
    correction = jpk_app.build_v7m(2026, 10, correction=True, reason="Korekta")
    with pytest.raises(ConflictError, match="uzgodnienia"):
        _submit_summary(correction)
    with pytest.raises(SubmissionConflictError):
        FilingRepository().create(
            form="JPK_V7M",
            year=2026,
            month=10,
            purpose=2,
            env="test",
            file_path=correction.file_path,
            sha256=sha256_hex(Path(correction.file_path).read_bytes()),
        )


def test_ambiguous_reference_is_blocked_even_outside_status_filter(monkeypatch):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    _history(path, "accepted", 200, "ORIG")
    _history(path, "submitted", 407, "DUP")
    _history(path, "submitted", 120, "ORIG", month=9)
    with pytest.raises(ConflictError, match="Niejednoznaczna"):
        jpk_app.status(reference="ORIG")
    monkeypatch.setattr(jpk_app.MFGatewayClient, "check_status", lambda *args: pytest.fail("MF"))
    assert "Niejednoznaczna" in jpk_app.status(year=2026, month=9)[0].error
    assert jpk_app.status(reference="DUP")[0].duplicate_of is None
    with pytest.raises(ConflictError, match="uzgodnienia"):
        _submit_summary(jpk_app.build_v7m(2026, 10, correction=True))


def test_reference_reservation_is_immutable_and_scoped_to_environment():
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    _history(path, "accepted", 200, "REF", env="prod")
    repo = FilingRepository()
    first = _history(path, "submitting", None, None)
    second = _history(path, "submitting", None, None, month=9)
    repo.update(first, reference_number="REF")
    assert repo.get_by_reference("REF", env="test").id == first
    with pytest.raises(ConflictError, match="przypisana"):
        repo.update(second, reference_number="REF")
    with pytest.raises(ConflictError, match="zmiany"):
        repo.update(first, reference_number="REPLACEMENT")
    assert repo.list(month=9)[0].reference_number is None


def test_duplicate_cannot_be_cleared_by_recovery_or_late_response():
    from jdg_ksiegowy.recovery import reconcile

    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    target = _history(path, "uncertain", 407, "DUP")
    repo = FilingRepository()
    duplicate = repo.get_by_reference("DUP")
    with pytest.raises(ValueError, match="duplikat"):
        reconcile("jpk", str(target))
    assert repo.update(target, status_code=None, error="timeout") == duplicate
    result, changed = repo.finish(
        duplicate,
        accepted=False,
        code=401,
        error="late",
        save_receipt=lambda: pytest.fail("unexpected UPO"),
    )
    assert not changed and result == duplicate


@pytest.mark.parametrize("when", ["before_confirm", "before_reservation"])
def test_intervening_attempt_requires_new_consent(when, monkeypatch):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    with pytest.raises(ConfirmationRequiredError) as first:
        jpk_app.submit(path)
    if when == "before_confirm":
        _history(path, "rejected", 401, "OTHER")
        with pytest.raises(ConfirmationRequiredError) as stale:
            jpk_app.submit(path, confirm=first.value.token)
        assert stale.value.summary == first.value.summary
        assert stale.value.token != first.value.token
    else:

        def intervene(*args):
            _history(path, "rejected", 401, "OTHER")
            return path

        monkeypatch.setattr(jpk_app, "_submission_copy", intervene)
        with pytest.raises(ConflictError, match="Historia"):
            jpk_app.submit(path, confirm=first.value.token)
    assert [f.reference_number for f in FilingRepository().list()] == ["OTHER"]


def test_changed_registry_invalidates_jpk_consent(monkeypatch):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    with pytest.raises(ConfirmationRequiredError) as first:
        jpk_app.submit(path)
    _sale("A2/10/2026", date(2026, 10, 25), "1000")
    monkeypatch.setattr(jpk_app, "MFGatewayClient", lambda: pytest.fail("stale consent"))
    with pytest.raises(ConfirmationRequiredError) as stale:
        jpk_app.submit(path, confirm=first.value.token)
    assert stale.value.token != first.value.token and "uwaga" in stale.value.summary
    assert not FilingRepository().list()


def test_first_declaration_has_nothing_to_compare():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    summary = _submit_summary(jpk_app.build_v7m(2026, 10))
    assert summary["poprzednio"] == "brak przyjętej deklaracji za 2026-09"
    assert "uwaga" not in summary


def test_declaration_is_compared_with_previous_month():
    _sale("A1/09/2026", date(2026, 9, 20), "1000")  # VAT 230
    _accept(jpk_app.build_v7m(2026, 9))
    _sale("A1/10/2026", date(2026, 10, 20), "500")  # VAT 115
    summary = _submit_summary(jpk_app.build_v7m(2026, 10))
    previous = summary["poprzednio"]
    assert previous["deklaracja"].startswith("2026-09, złożona ")
    assert previous["P_38"] == "230 (zmiana -115)"
    assert previous["P_48"] == "0 (bez zmian)"
    assert previous["P_51"] == "230 (zmiana -115)"
    assert "uwaga" not in summary


def _edit_xml(path, field, value):
    root = etree.parse(str(path))
    root.find(f".//{{*}}{field}").text = value
    root.write(str(path), encoding="UTF-8", xml_declaration=True)
    assert jpk_app.validate_file(path).valid


@pytest.mark.parametrize("ewp", [False, True])
def test_wrong_taxpayer_stops_before_consent(ewp):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    built = jpk_app.build_ewp(2026) if ewp else jpk_app.build_v7m(2026, 10)
    path = Path(built.file_path)
    foreign_nip = "5260250274" if settings.seller.nip != "5260250274" else "1132191233"
    _edit_xml(path, "NIP", foreign_nip)
    with pytest.raises(ConflictError, match="NIP") as conflict:
        jpk_app.submit(path)
    assert foreign_nip not in str(conflict.value.to_dict())
    assert not FilingRepository().list()


def test_accepted_xml_of_other_taxpayer_cannot_supply_vat_or_comparison(monkeypatch):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    _accept(jpk_app.build_v7m(2026, 10))
    _accept(jpk_app.build_ewp(2026))
    other = "1132191233" if settings.seller.nip != "1132191233" else "5260250274"
    monkeypatch.setattr(settings.seller, "nip", other)
    ledger = VatLedger.load()
    with pytest.raises(ConflictError, match="NIP"):
        ledger.carry_forward((2026, 11))
    assert ledger.due_history((2026, 11))[(2026, 10)] is None
    with pytest.raises(ConflictError, match="NIP"):
        _submit_summary(jpk_app.build_ewp(2026, correction=True))


@pytest.mark.parametrize("changes", [{"month": 9}, {"year": 2025}, {"purpose": 2}])
def test_accepted_xml_header_must_match_filing_record(changes):
    path = Path(jpk_app.build_v7m(2026, 10).file_path)
    _history(path, "accepted", 200, "ORIG", **changes)
    with pytest.raises(ConflictError, match="Nagłówek"):
        VatLedger.load().carry_forward((2026, 11))


def test_v7m_records_only_preserves_the_latest_declaration_and_comparison():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    _accept(jpk_app.build_v7m(2026, 10))
    correction = jpk_app.build_v7m(2026, 10, correction=True, scope=V7mScope.DECLARATION)
    invoices = jpk_app.InvoiceRepository().list(year=2026, month=10)
    xml = generate_jpk_v7m(
        invoices, 10, 2026, correction=1, carry_forward=Decimal(28), scope=V7mScope.DECLARATION
    )
    Path(correction.file_path).write_bytes(xml.encode())
    assert _submit_summary(correction)["zakres"] == "deklaracja"
    _accept(correction)
    records = jpk_app.build_v7m(2026, 10, correction=True)
    path = Path(records.file_path)
    root = etree.parse(str(path)).getroot()
    root.remove(root.find("{*}Deklaracja"))
    root.find(".//{*}NazwaKontrahenta").text = "Poprawiona nazwa"
    path.write_bytes(etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    assert jpk_app.validate_file(path).valid
    summary = _submit_summary(records)
    assert summary["zakres"] == "ewidencja" and "P_51" not in summary
    assert summary["deklaracja_bez_zmian"]["P_51"] == "87"
    assert summary["PodatekNalezny"] == "115.00"
    _accept(records)
    assert VatLedger.load().due_history((2026, 11))[(2026, 10)] == 87
    following = _submit_summary(jpk_app.build_v7m(2026, 11))
    assert following["poprzednio"]["P_51"].startswith("87 ")
    path.write_bytes(b"edited")
    with pytest.raises(ConflictError, match="SHA-256"):
        VatLedger.load().carry_forward((2026, 11))
    assert VatLedger.load().due_history((2026, 11))[(2026, 10)] is None


def test_v7m_records_only_preserves_nonzero_surplus_through_multiple_corrections():
    full = jpk_app.build_v7m(2026, 10)
    Path(full.file_path).write_bytes(
        generate_jpk_v7m([], 10, 2026, carry_forward=Decimal(123)).encode()
    )
    _accept(full)
    for name in ("System A", "System B"):
        records = jpk_app.build_v7m(2026, 10, correction=True, scope=V7mScope.RECORDS)
        _edit_xml(Path(records.file_path), "NazwaSystemu", name)
        assert _submit_summary(records)["deklaracja_bez_zmian"]["P_62"] == "123"
        _accept(records)
    assert jpk_app.build_v7m(2026, 11).vat_carry_forward == 123
    Path(full.file_path).write_bytes(b"edited")
    with pytest.raises(ConflictError, match="SHA-256"):
        VatLedger.load().carry_forward((2026, 11))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("LiczbaWierszySprzedazy", "2"),
        ("PodatekNalezny", "0.00"),
        ("LiczbaWierszyZakupow", "1"),
        ("PodatekNaliczony", "1.00"),
    ],
)
def test_records_controls_must_match_rows(field, value):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    _accept(jpk_app.build_v7m(2026, 10))
    records = jpk_app.build_v7m(2026, 10, correction=True, scope=V7mScope.RECORDS)
    _edit_xml(Path(records.file_path), field, value)
    with pytest.raises(InvalidInputError, match=field):
        _submit_summary(records)


def test_records_only_rechecks_registry_and_blocks_changed_tax_base(monkeypatch):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    _accept(jpk_app.build_v7m(2026, 10))
    records = jpk_app.build_v7m(2026, 10, correction=True, scope=V7mScope.RECORDS)
    path = Path(records.file_path)
    with pytest.raises(ConfirmationRequiredError) as first:
        jpk_app.submit(path)
    assert "uwaga" not in first.value.summary
    _sale("A2/10/2026", date(2026, 10, 22), "250")
    monkeypatch.setattr(jpk_app, "MFGatewayClient", lambda: pytest.fail("stale consent"))
    with pytest.raises(ConfirmationRequiredError) as stale:
        jpk_app.submit(path, confirm=first.value.token)
    assert "K_19" in stale.value.summary["uwaga"]
    _edit_xml(path, "K_19", "501.00")
    with pytest.raises(ConflictError, match="sumy pól"):
        jpk_app.submit(path)


def test_v7m_without_declaration_is_not_a_zero_declaration():
    built = jpk_app.build_v7m(2026, 10, correction=True)
    path = Path(built.file_path)
    root = etree.parse(str(path)).getroot()
    root.remove(root.find("{*}Deklaracja"))
    path.write_bytes(etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    assert jpk_app.validate_file(path).valid
    with pytest.raises(InvalidInputError, match="części deklaracyjnej"):
        jpk_app.submit(path)
    _accept(built)
    assert VatLedger.load().due_history((2026, 11))[(2026, 10)] is None


def test_ewp_partial_year_compares_only_income_in_provided_range():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    built = jpk_app.build_ewp(2026)
    _edit_xml(Path(built.file_path), "DataOd", "2026-10-01")
    _sale("A1/09/2026", date(2026, 9, 20), "900")
    summary = _submit_summary(built)
    assert summary["zakres"] == "2026-10-01 – 2026-12-31"
    assert summary["LiczbaWierszy"] == "1"
    assert "uwaga" not in summary


def test_ewp_second_correction_has_correction_purpose_and_valid_schema():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    first = jpk_app.build_ewp(2026, correction=True)
    second = jpk_app.build_ewp(2026, correction=True)
    assert (first.correction_no, second.correction_no) == (1, 2)
    assert _submit_summary(second)["cel"] == "korekta"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("SumaPrzychodow", "0.00"),
        ("LiczbaWierszy", "2"),
        ("K_3", "2025-12-31"),
        ("DataDo", "2027-01-01"),
    ],
)
def test_ewp_unsupported_or_inconsistent_file_does_not_get_token(field, value):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    path = Path(jpk_app.build_ewp(2026).file_path)
    _edit_xml(path, field, value)
    with pytest.raises(InvalidInputError):
        jpk_app.submit(path)
    assert not FilingRepository().list()


def test_ewp_request_uses_exact_dates_and_separate_annual_history():
    for day in (4, 5, 6, 7):
        _sale(f"A{day}/10/2026", date(2026, 10, day), "500")
    request = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 5), date_to=date(2026, 10, 6)
    )
    summary = _submit_summary(request)
    assert summary["cel"] == "na żądanie" and summary["DocumentType"] == "JPKAH"
    assert summary["zakres"] == "2026-10-05 – 2026-10-06"
    assert summary["SumaPrzychodow"] == "1000.00" and request.invoice_count == 2
    assert "poprzednio" not in summary and "uwaga" not in summary
    _accept(request)
    annual = jpk_app.build_ewp(2026)
    assert _submit_summary(annual)["DocumentType"] == "JPK"
    _accept(annual)
    another = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 7), date_to=date(2026, 10, 7)
    )
    assert _submit_summary(another)["LiczbaWierszy"] == "1"
    _accept(another)
    correction = _submit_summary(jpk_app.build_ewp(2026, correction=True))
    assert correction["poprzednio"]["SumaPrzychodow"].startswith("2000.00 ")
    assert correction["DocumentType"] == "JPK"
    rebuilt = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 5), date_to=date(2026, 10, 6)
    )
    _edit_xml(Path(rebuilt.file_path), "DataWytworzeniaJPK", "2027-01-03T11:10:01")
    with pytest.raises(ConflictError, match="ten sam zakres"):
        _submit_summary(rebuilt)


@pytest.mark.parametrize(
    "options",
    [
        {"on_request": True},
        {"date_from": date(2026, 1, 1), "date_to": date(2026, 12, 31)},
        {
            "on_request": True,
            "date_from": date(2026, 1, 1),
            "date_to": date(2026, 12, 31),
            "correction": True,
        },
        {"on_request": True, "date_from": date(2026, 2, 1), "date_to": date(2026, 1, 31)},
        {"on_request": True, "date_from": date(2025, 12, 31), "date_to": date(2026, 1, 31)},
        {"on_request": True, "date_from": date(2026, 1, 1), "date_to": date(2026, 1, 31)},
    ],
)
def test_ewp_request_invalid_or_empty_period_creates_no_file(options):
    with pytest.raises(InvalidInputError):
        jpk_app.build_ewp(2026, **options)
    assert not list(jpk_app.DATA_DIR.rglob("*.xml"))


def test_ewp_pending_request_does_not_block_annual_filing():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    request = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)
    )
    _history(
        Path(request.file_path), "submitted", 120, "REQ", month=None, purpose=0, form="JPK_EWP"
    )
    with pytest.raises(ConflictError, match="uzgodnienia"):
        _submit_summary(request)
    annual = jpk_app.build_ewp(2026)
    assert _submit_summary(annual)["cel"] == "złożenie"
    _accept(annual)
    assert FilingRepository().get_by_reference("REQ").status == "submitted"


def test_request_key_blocks_rebuilds_and_stays_immutable_until_reconciled():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    built = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)
    )
    path = Path(built.file_path)
    repo = FilingRepository()
    fields = dict(
        form="JPK_EWP",
        year=2026,
        month=None,
        purpose=0,
        env="test",
        file_path=str(path),
        sha256=sha256_hex(path.read_bytes()),
    )
    first = repo.create(**fields, request_id="A   23/1")
    assert first.request_id == "A 23/1"
    with pytest.raises(ConflictError):
        repo.update(first.id, request_id="B")
    with pytest.raises(SubmissionConflictError):
        repo.create(**fields, request_id="a 23/1")
    with pytest.raises(ConflictError, match="uzgodnienia"):
        jpk_app.submit(path, request_id="a 23/1")
    with pytest.raises(ConfirmationRequiredError):
        jpk_app.submit(path, request_id="B")
    second = repo.create(**fields, request_id="B")
    repo.update(second.id, status="accepted", status_code=200)
    changed = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 2), date_to=date(2026, 10, 31)
    )
    with pytest.raises(ConflictError, match="identyfikatora"):
        jpk_app.submit(Path(changed.file_path), request_id="b")
    with pytest.raises(SubmissionConflictError):
        repo.create(**(fields | {"sha256": "changed"}), request_id="B")
    repo.update(first.id, status="rejected", status_code=401)
    assert repo.create(**fields, request_id="A 23/1").id != first.id


def test_ewp_parallel_reservation_for_other_case_requires_updated_preview(monkeypatch):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    built = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)
    )
    path = Path(built.file_path)
    with pytest.raises(ConfirmationRequiredError) as first:
        jpk_app.submit(path, request_id="A")

    def intervene(*args):
        _history(
            path, "submitted", 120, "REF-B", month=None, form="JPK_EWP", purpose=0, request_id="B"
        )
        return path

    monkeypatch.setattr(jpk_app, "_submission_copy", intervene)
    with pytest.raises(ConflictError, match="Historia"):
        jpk_app.submit(path, request_id="A", confirm=first.value.token)
    with pytest.raises(ConfirmationRequiredError) as changed:
        jpk_app.submit(path, request_id="A", confirm=first.value.token)
    assert changed.value.summary["ten_sam_plik_w_innych_sprawach"][0]["request_id"] == "B"
    assert [f.request_id for f in FilingRepository().list()] == ["B"]


def test_request_id_does_not_bypass_legacy_history_or_apply_to_annual_filing():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    request = jpk_app.build_ewp(
        2026, on_request=True, date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)
    )
    path = Path(request.file_path)
    for bad in (" ", "x" * 121, "A\x00B"):
        with pytest.raises(InvalidInputError):
            jpk_app.submit(path, request_id=bad)
    for built in (jpk_app.build_ewp(2026), jpk_app.build_v7m(2026, 10)):
        with pytest.raises(InvalidInputError):
            jpk_app.submit(Path(built.file_path), request_id="A")
    _accept(request)
    with pytest.raises(ConflictError):
        jpk_app.submit(path, request_id="B")


def test_ewp_registry_change_invalidates_consent(monkeypatch):
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    path = Path(jpk_app.build_ewp(2026).file_path)
    with pytest.raises(ConfirmationRequiredError) as first:
        jpk_app.submit(path)
    _sale("A2/10/2026", date(2026, 10, 24), "1000")
    monkeypatch.setattr(jpk_app, "MFGatewayClient", lambda: pytest.fail("stale consent"))
    with pytest.raises(ConfirmationRequiredError) as stale:
        jpk_app.submit(path, confirm=first.value.token)
    assert "SumaPrzychodow 500.00 zamiast 1500" in stale.value.summary["uwaga"]
    assert stale.value.token != first.value.token


def test_ewp_rebuild_and_comparison_preserve_original():
    _sale("A1/09/2026", date(2026, 9, 20), "1000")
    first = jpk_app.build_ewp(2026)
    _accept(first)
    path = Path(first.file_path)
    sent = path.read_bytes()
    assert jpk_app.build_ewp(2026).file_path != first.file_path
    assert path.read_bytes() == sent
    correction = jpk_app.build_ewp(2026, correction=True)
    path.write_bytes(b"edited")
    with pytest.raises(ConflictError, match="SHA-256"):
        _submit_summary(correction)


def test_previous_month_from_other_environment_is_ignored():
    _sale("A1/09/2026", date(2026, 9, 20), "1000")
    _accept(jpk_app.build_v7m(2026, 9), env="prod")
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    summary = _submit_summary(jpk_app.build_v7m(2026, 10))
    assert summary["poprzednio"] == "brak przyjętej deklaracji za 2026-09"


def test_correction_is_compared_with_corrected_declaration():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    _accept(jpk_app.build_v7m(2026, 10))
    _sale("A2/10/2026", date(2026, 10, 25), "1000")
    correction = jpk_app.build_v7m(2026, 10, correction=True, reason="Pominięta faktura A2")
    summary = _submit_summary(correction)
    assert summary["cel"] == "korekta"
    assert summary["poprzednio"]["deklaracja"].startswith("2026-10, złożona ")
    assert summary["poprzednio"]["P_38"] == "115 (zmiana +230)"
    assert "uwaga" not in summary


def test_zero_declaration_with_invoices_in_registry_is_flagged():
    built = jpk_app.build_v7m(2026, 10)  # pusty rejestr: deklaracja zerowa
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    note = _submit_summary(built)["uwaga"]
    assert "rejestru za 2026-10" in note
    assert "P_38 0 zamiast 115" in note and "P_51 0 zamiast 115" in note
    assert "P_48" not in note


def test_stale_file_is_flagged_after_registry_change():
    _sale("A1/10/2026", date(2026, 10, 20), "500")
    built = jpk_app.build_v7m(2026, 10)
    _sale("A2/10/2026", date(2026, 10, 25), "1000")
    assert "P_38 115 zamiast 345" in _submit_summary(built)["uwaga"]


# --- KSeF ------------------------------------------------------------------------------


def _issue(nip: str, day: date, net: str, description: str) -> str:
    view = invoices_app.issue_invoice(
        invoices_app.IssueInvoiceInput(
            buyer_nip=nip,
            buyer_name="Klient",
            buyer_address="ul. B 2, 00-950 Warszawa",
            issue_date=day,
            net=Decimal(net),
            description=description,
        )
    )
    return view.number


def test_ksef_summary_shows_previous_invoice_of_the_same_buyer():
    october = _issue("1132191233", date(2026, 10, 31), "10000", "Programowanie: październik")
    _issue("5260250274", date(2026, 11, 5), "50", "Inny nabywca, ta sama nazwa")
    november = _issue("1132191233", date(2026, 11, 30), "12000", "Programowanie: listopad")
    _issue("1132191233", date(2026, 12, 31), "9000", "Pozniejsza faktura")
    summary = _summary(ksef_app.send_invoice, november)
    assert summary["poprzednia_faktura"] == {
        "numer": october,
        "data": "2026-10-31",
        "brutto": "12300.00 (zmiana +2460.00)",
        "opis": "Programowanie: październik",
    }


def test_ksef_summary_for_first_invoice_of_the_buyer():
    number = _issue("1132191233", date(2026, 11, 10), "1000", "Usługa")
    summary = _summary(ksef_app.send_invoice, number)
    assert summary["poprzednia_faktura"] == "brak, to pierwsza faktura dla tego nabywcy"


# --- Panel zgody w terminalu -----------------------------------------------------------


def test_summary_panel_renders_comparison_as_rows():
    err = ConfirmationRequiredError(
        action="jpk.submit",
        token="abc",
        summary={
            "poprzednio": {
                "deklaracja": "2026-09, złożona 2026-10-24",
                "P_51": "230 (zmiana -115)",
            },
            "kopia": ["a@example.com", "b@example.com"],
            "uwaga": "Opis [P_38] z nawiasami",
        },
    )
    console = Console(file=io.StringIO(), width=120, record=True)
    console.print(_summary_panel(err))
    text = console.export_text()
    assert "{" not in text and "['" not in text
    assert "230 (zmiana -115)" in text and "b@example.com" in text
    assert "Opis [P_38] z nawiasami" in text
