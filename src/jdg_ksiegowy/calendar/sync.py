"""Synchronizacja terminow podatkowych z Google Calendar (reconcile, idempotentny).

Zrodlo prawdy: Dashboard.snapshot().reminders (terminy podatkowe + faktury). Kazde
przypomnienie ma stabilny `key`; mapujemy je na wydarzenia calodniowe i uzgadniamy
ze stanem kalendarza: tworzymy brakujace, aktualizujemy zmienione, usuwamy osierocone
(np. po oznaczeniu faktury jako zaplaconej).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from jdg_ksiegowy.calendar.gcal import KEY_PROP, MANAGED_FLAG, GCalClient, GCalError
from jdg_ksiegowy.calendar.guard import calendar_writer
from jdg_ksiegowy.status.dashboard import Dashboard, Reminder, ReminderLevel


@dataclass(frozen=True)
class DesiredEvent:
    key: str
    summary: str
    day: date
    description: str


class CalendarConflict(BaseModel):
    key: str
    reminder_count: int
    event_ids: list[str]


@dataclass
class SyncResult:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    dry_run: bool = False
    conflicts: list[CalendarConflict] = field(default_factory=list)
    calendar_missing: bool = False


def _fmt_amount(amount: Decimal | None) -> str:
    """1234.5 -> '1 234,50 zł' (separator tysiecy = spacja, dziesietny = przecinek)."""
    if amount is None:
        return ""
    s = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    return f"{s} zł"


def _summary(reminder: Reminder) -> str:
    amt = _fmt_amount(reminder.amount)
    return f"{reminder.label}: {amt}" if amt else reminder.label


def reminders_to_events(reminders: list[Reminder]) -> list[DesiredEvent]:
    """Zamien przypomnienia (z kluczem) na pozadane wydarzenia kalendarza."""
    events: list[DesiredEvent] = []
    for r in reminders:
        if not r.key or r.level is ReminderLevel.PAID:
            continue  # bez klucza (idempotencja) albo juz zaplacone — znika z kalendarza
        desc = [f"Termin: {r.due_date.isoformat()}"]
        if r.amount is not None:
            desc.insert(0, f"Kwota (szacunkowo): {_fmt_amount(r.amount)}")
        desc.append("Wygenerowano automatycznie przez JDG Księgowy.")
        events.append(
            DesiredEvent(
                key=r.key, summary=_summary(r), day=r.due_date, description="\n".join(desc)
            )
        )
    return events


def _needs_update(event: dict, desired: DesiredEvent) -> bool:
    if event.get("summary") != desired.summary:
        return True
    start = (event.get("start") or {}).get("date")
    return start != desired.day.isoformat()


def sync_reminders(
    today: date | None = None,
    *,
    dry_run: bool = False,
    client: GCalClient | None = None,
) -> SyncResult:
    """Uzgodnij terminy z kalendarzem. `client` wstrzykiwalny (testy)."""
    client = client or GCalClient()
    if dry_run:
        return _reconcile(client, today, dry_run=True)
    with calendar_writer():
        return _reconcile(client, today, dry_run=False)


def _reconcile(client: GCalClient, today: date | None, *, dry_run: bool) -> SyncResult:
    snap = Dashboard(today=today).snapshot()
    desired = reminders_to_events(snap.reminders)
    cal_id = client.ensure_calendar(create=not dry_run)
    if not cal_id and not dry_run:
        raise GCalError("Google nie zwrócił identyfikatora kalendarza.")
    result = SyncResult(dry_run=dry_run, calendar_missing=cal_id is None)
    by_key: dict[str, list[dict]] = defaultdict(list)
    events = client.list_managed_events(cal_id) if cal_id is not None else []
    for ev in events:
        props = (ev.get("extendedProperties") or {}).get("private") or {}
        key = props.get(KEY_PROP)
        if props.get(MANAGED_FLAG) == "1" and isinstance(key, str) and key:
            by_key[key].append(ev)

    # Najpierw porównaj obie strony. Nie wybieraj rekordu na podstawie kolejności API.
    counts = Counter(d.key for d in desired)
    blocked = set()
    for key in sorted(counts.keys() | by_key.keys()):
        group = by_key.get(key, [])
        if counts[key] > 1 or len(group) > 1 or any(not ev.get("id") for ev in group):
            blocked.add(key)
            result.conflicts.append(
                CalendarConflict(
                    key=key,
                    reminder_count=counts[key],
                    event_ids=sorted(ev["id"] for ev in group if ev.get("id")),
                )
            )

    for d in desired:
        if d.key in blocked:
            continue
        existing = by_key[d.key][0] if d.key in by_key else None
        if existing is None:
            if not dry_run and cal_id is not None:
                client.upsert_event(
                    cal_id, key=d.key, summary=d.summary, day=d.day, description=d.description
                )
            result.created.append(d.key)
        elif _needs_update(existing, d):
            if not dry_run and cal_id is not None:
                client.upsert_event(
                    cal_id,
                    key=d.key,
                    summary=d.summary,
                    day=d.day,
                    description=d.description,
                    existing_event_id=existing["id"],
                )
            result.updated.append(d.key)
        else:
            result.unchanged.append(d.key)

    states = {r.key: r.level for r in [*snap.reminders, *snap.prior_reminders]}
    for key, group in by_key.items():
        if key not in counts and key not in blocked:
            if (
                key.startswith(("ryczalt-", "zus-", "vat_jpk-"))
                and states.get(key) != ReminderLevel.PAID
            ):
                if states.get(key) == ReminderLevel.REVIEW:
                    result.unchanged.append(key)
                else:
                    result.conflicts.append(
                        CalendarConflict(
                            key=key,
                            reminder_count=0,
                            event_ids=[group[0]["id"]],
                        )
                    )
                continue
            if not dry_run and cal_id is not None:
                client.delete_event(cal_id, group[0]["id"])
            result.deleted.append(key)

    return result
