"""Testy synchronizacji terminow z Google Calendar — fake klient, zero sieci."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from jdg_ksiegowy.calendar.sync import (
    SyncResult,
    _fmt_amount,
    reminders_to_events,
    sync_reminders,
)
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.status.dashboard import Dashboard, Reminder, ReminderLevel

TODAY = date(2026, 6, 7)  # poprzedni miesiac = maj -> klucze *-2026-05


@pytest.fixture(autouse=True)
def local_calendar_state(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.calendar, "state_path", str(tmp_path / "calendar.json"))


class FakeGCal:
    """Atrapa GCalClient — rejestruje wywolania zapisu, zwraca wstrzyknięte eventy."""

    def __init__(self, existing: list[dict] | None = None):
        self.existing = existing or []
        self.created: list[str] = []
        self.updated: list[str] = []
        self.deleted: list[str] = []
        self.calendar_ensured = False
        self.calendar_created = False

    def ensure_calendar(self, *, create: bool = True) -> str:
        self.calendar_ensured = True
        if create:
            self.calendar_created = True
        return "cal1"

    def list_managed_events(self, calendar_id: str) -> list[dict]:
        return list(self.existing)

    def upsert_event(self, calendar_id, *, key, summary, day, description, existing_event_id=None):
        if existing_event_id:
            self.updated.append(key)
            return "updated"
        self.created.append(key)
        return "created"

    def delete_event(self, calendar_id, event_id):
        self.deleted.append(event_id)


def _event(key: str, summary: str, day_iso: str, event_id: str) -> dict:
    return {
        "id": event_id,
        "summary": summary,
        "start": {"date": day_iso},
        "extendedProperties": {"private": {"jdg_managed": "1", "jdg_key": key}},
    }


# --- formatowanie kwot (asercje bez literalu separatora tysiecy) ---


def test_fmt_amount_polish_format():
    out = _fmt_amount(Decimal("2520.00"))
    assert out.startswith("2") and "520,00" in out and out.endswith("zł")
    small = _fmt_amount(Decimal("5.00"))
    assert small.startswith("5,00") and small.endswith("zł")
    assert _fmt_amount(None) == ""


# --- mapowanie przypomnien -> wydarzenia ---


def test_reminders_to_events_key_and_summary():
    rem = Reminder(
        label="Ryczalt za 05/2026",
        due_date=date(2026, 6, 20),
        amount=Decimal("2520.00"),
        level=ReminderLevel.INFO,
        days_until=13,
        key="ryczalt-2026-05",
    )
    events = reminders_to_events([rem])
    assert len(events) == 1
    assert events[0].key == "ryczalt-2026-05"
    assert events[0].day == date(2026, 6, 20)
    assert events[0].summary.startswith("Ryczalt za 05/2026:")
    assert "520,00" in events[0].summary


def test_reminder_without_key_skipped():
    rem = Reminder("X", date(2026, 6, 20), None, ReminderLevel.INFO, 13, key="")
    assert reminders_to_events([rem]) == []


# --- reconcile: create / idempotent / update / delete / dry-run ---


def test_sync_creates_tax_reminders_on_empty_calendar(isolated_db):
    fake = FakeGCal()
    result = sync_reminders(today=TODAY, client=fake)
    assert fake.calendar_ensured
    assert set(result.created) == {"ryczalt-2026-05", "zus-2026-05", "vat_jpk-2026-05"}
    assert not result.updated and not result.deleted


def test_sync_idempotent(isolated_db):
    snap = Dashboard(today=TODAY).snapshot()
    desired = reminders_to_events(snap.reminders)
    existing = [
        _event(d.key, d.summary, d.day.isoformat(), f"ev{i}") for i, d in enumerate(desired)
    ]
    fake = FakeGCal(existing=existing)

    result = sync_reminders(today=TODAY, client=fake)

    assert len(result.unchanged) == len(desired)
    assert not result.created and not result.updated and not result.deleted
    assert not fake.created and not fake.updated and not fake.deleted


def test_sync_updates_changed_summary(isolated_db):
    snap = Dashboard(today=TODAY).snapshot()
    desired = reminders_to_events(snap.reminders)
    stale = [_event(desired[0].key, "STARA TRESC", desired[0].day.isoformat(), "ev0")]
    fake = FakeGCal(existing=stale)

    result = sync_reminders(today=TODAY, client=fake)

    assert desired[0].key in result.updated
    assert desired[0].key in fake.updated


def test_sync_deletes_orphan_event(isolated_db):
    orphan = [_event("invoice-A1/05/2026", "Faktura A1/05/2026", "2026-06-01", "evX")]
    fake = FakeGCal(existing=orphan)

    result = sync_reminders(today=TODAY, client=fake)

    assert "invoice-A1/05/2026" in result.deleted
    assert fake.deleted == ["evX"]


def test_dry_run_writes_nothing(isolated_db):
    fake = FakeGCal()
    result = sync_reminders(today=TODAY, dry_run=True, client=fake)
    assert result.dry_run is True
    assert len(result.created) == 3
    assert fake.created == []
    # Sam podglad nie moze zalozyc kalendarza ani zapisac stanu.
    assert fake.calendar_created is False


# --- kwota VAT liczona (nie None) ---


def test_vat_reminder_has_amount(isolated_db):
    from tests.helpers import InvoiceRow, save_invoice

    save_invoice(
        InvoiceRow(
            id="i-may",
            number="A1/05/2026",
            issue_date=date(2026, 5, 10),
            sale_date=date(2026, 5, 10),
            payment_due=date(2026, 5, 24),
            buyer_name="Klient",
            buyer_nip="5260250274",
            total_net=Decimal("1000"),
            total_vat=Decimal("230"),
            total_gross=Decimal("1230"),
            vat_rate=Decimal("23"),
            paid_at=None,
        )
    )
    snap = Dashboard(today=TODAY).snapshot()
    vat_rem = next(r for r in snap.reminders if r.key == "vat_jpk-2026-05")
    assert vat_rem.amount == Decimal("230")


def test_sync_result_default_lists():
    r = SyncResult()
    assert r.created == [] and r.dry_run is False and r.conflicts == []


@pytest.mark.parametrize("ids", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("active", [True, False])
def test_duplicate_events_are_reported_without_changes(isolated_db, ids, dry_run, active):
    key = "vat_jpk-2026-05" if active else "unused"
    events = [_event(key, "old", "2026-01-01", event_id) for event_id in ids]
    events.append(_event("orphan", "old", "2026-01-01", "remove"))
    fake = FakeGCal(events)
    result = sync_reminders(today=TODAY, client=fake, dry_run=dry_run)
    (conflict,) = result.conflicts
    assert conflict.key == key and conflict.event_ids == ["a", "b"]
    assert conflict.reminder_count == int(active)
    assert key not in result.created + result.updated + result.deleted + result.unchanged
    assert result.deleted == ["orphan"] and len(result.created) == 3 - int(active)
    assert fake.deleted == ([] if dry_run else ["remove"])
    assert fake.created == ([] if dry_run else result.created)
    assert not fake.updated


@pytest.mark.parametrize("with_event", [True, False])
def test_duplicate_reminders_never_create_or_replace_events(monkeypatch, with_event):
    item = Reminder("X", TODAY, None, ReminderLevel.INFO, 0, key="x")
    monkeypatch.setattr(
        Dashboard,
        "snapshot",
        lambda self: SimpleNamespace(reminders=[item, item], prior_reminders=[]),
    )
    fake = FakeGCal([_event("x", "old", "2026-01-01", "keep")] if with_event else [])
    result = sync_reminders(today=TODAY, client=fake)
    (conflict,) = result.conflicts
    assert conflict.reminder_count == 2 and conflict.event_ids == (["keep"] if with_event else [])
    assert not fake.deleted and not fake.updated and not fake.created


def test_missing_event_id_blocks_replacement_and_deletion(isolated_db):
    events = [_event(key, "old", "2026-01-01", "x") for key in ("vat_jpk-2026-05", "orphan")]
    for event in events:
        del event["id"]
    fake = FakeGCal(events)
    result = sync_reminders(today=TODAY, client=fake)
    assert [(c.key, c.reminder_count, c.event_ids) for c in result.conflicts] == [
        ("orphan", 0, []),
        ("vat_jpk-2026-05", 1, []),
    ]
    assert "vat_jpk-2026-05" not in fake.created
    assert not fake.deleted and not fake.updated


def test_calendar_conflicts_in_app_output(isolated_db, monkeypatch):
    from jdg_ksiegowy.app import system
    from jdg_ksiegowy.calendar import sync

    unmanaged = _event("private", "ordinary", "2026-01-01", "manual")
    del unmanaged["extendedProperties"]["private"]["jdg_managed"]
    fake = FakeGCal([unmanaged] + [_event("x", "old", "2026-01-01", i) for i in ("1", "2")])
    monkeypatch.setattr(sync, "GCalClient", lambda: fake)
    monkeypatch.setattr(system.settings.calendar, "enabled", True)
    monkeypatch.setattr(system.settings.calendar, "credentials_path", "fake.json")
    data = system.calendar_sync(today=TODAY, dry_run=True).model_dump(mode="json")
    assert data["conflicts"] == [{"key": "x", "reminder_count": 0, "event_ids": ["1", "2"]}]
    assert data["deleted"] == []


@pytest.mark.parametrize("later", [date(2026, 7, 1), date(2027, 1, 1)])
def test_b16_vat_survives_rollover_until_payment_and_acceptance(
    isolated_db, monkeypatch, tmp_path, later
):
    from pathlib import Path

    from jdg_ksiegowy.app import jpk, system, tax
    from jdg_ksiegowy.app.confirm import sha256_hex
    from jdg_ksiegowy.registry.repository import FilingRepository
    from tests.helpers import InvoiceRow, save_invoice

    monkeypatch.setattr(jpk, "DATA_DIR", tmp_path / "data")
    save_invoice(InvoiceRow("A1/05/2026", date(2026, 5, 25), Decimal(100)))
    key = "vat_jpk-2026-05"
    previous = next(
        i for i in Dashboard(today=date(2026, 6, 30)).snapshot().reminders if i.key == key
    )
    assert previous.amount == 23 and previous.level == ReminderLevel.OVERDUE
    fake = FakeGCal([_event(key, previous.label, previous.due_date.isoformat(), "old")])
    review = next(i for i in system.status(later).review_required if i.key == key)
    assert review.amount == 23 and review.level == "review"
    assert key in sync_reminders(today=later, client=fake).unchanged
    tax.record_payment("vat", 2026, 5, Decimal(23), date(2026, 6, 30))
    assert key in sync_reminders(today=later, client=fake).unchanged
    assert fake.deleted == []
    built = jpk.build_v7m(2026, 5)
    repo = FilingRepository()
    filing = repo.create(
        form="JPK_V7M",
        year=2026,
        month=5,
        purpose=1,
        env="test",
        file_path=built.file_path,
        sha256=sha256_hex(Path(built.file_path).read_bytes()),
    )
    repo.update(filing.id, status="accepted")
    assert key in sync_reminders(today=later, client=fake, dry_run=True).deleted
    assert fake.deleted == []
    assert key in sync_reminders(today=later, client=fake).deleted
    assert fake.deleted == ["old"]
    Path(built.file_path).write_bytes(b"edited")
    assert key in sync_reminders(today=later, client=fake).unchanged
    assert fake.deleted == ["old"]


def test_b16_unknown_history_preserves_old_event_and_reports_conflict(isolated_db):
    key = "zus-2025-12"
    fake = FakeGCal([_event(key, "ZUS", "2026-01-20", "old")])
    result = sync_reminders(today=TODAY, client=fake)
    assert not fake.deleted and not fake.updated
    assert [c.key for c in result.conflicts] == [key]
