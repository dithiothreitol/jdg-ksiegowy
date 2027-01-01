"""Dziennik audytu czynnosci zmieniajacych stan lub wysylajacych dane na zewnatrz.

Aktor (cli / mcp / cron) ustawia adapter wejsciowy przez `set_actor`. Szczegoly
sa zapisywane jako JSON — bez sekretow (tokenow, hasel, PESEL).
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select, text

from jdg_ksiegowy.registry.db import AuditRecord, get_session, init_db

Outcome = Literal["ok", "error", "refused", "pending"]

_actor: ContextVar[str] = ContextVar("jdg_actor", default="cli")


def set_actor(actor: str) -> None:
    _actor.set(actor)


def audit(
    action: str,
    target: str | None,
    outcome: Outcome,
    detail: dict[str, Any],
    *,
    migrate: bool = True,
) -> None:
    if migrate:
        init_db()
    with get_session() as s:
        s.add(
            AuditRecord(
                ts=datetime.now(),
                actor=_actor.get(),
                action=action,
                target=target,
                outcome=outcome,
                detail=json.dumps(detail, ensure_ascii=False, default=str),
            )
        )
        s.commit()


def recent(limit: int = 50) -> list[AuditRecord]:
    init_db()
    with get_session() as s:
        return list(s.scalars(select(AuditRecord).order_by(AuditRecord.id.desc()).limit(limit)))


def _last_entry(action: str, target: str):
    return (
        select(AuditRecord)
        .where(AuditRecord.action == action, AuditRecord.target == target)
        .order_by(AuditRecord.id.desc())
        .limit(1)
    )


def last_id(action: str, target: str) -> int | None:
    init_db()
    with get_session() as s:
        return s.scalar(_last_entry(action, target).with_only_columns(AuditRecord.id))


def logged(action: str, target: str) -> bool:
    """Czy dziennik ma wpis tej czynnosci dla celu (np. odmowe zgloszenia faktury przez gre)."""
    return last_id(action, target) is not None


def last_detail(action: str, target: str) -> dict[str, Any] | None:
    """Brak wpisu daje None. Starszy wpis bez szczegółów nadal blokuje ponowienie."""
    init_db()
    with get_session() as s:
        entry = s.scalar(_last_entry(action, target))
        if entry is None:
            return None
        try:
            detail = json.loads(entry.detail or "{}")
        except ValueError:
            return {}
        return detail if isinstance(detail, dict) else {}


def start_attempt(
    action: str, target: str, previous: int | None, *, detail: dict[str, Any] | None = None
) -> bool:
    """Jedna próba dla zatwierdzonego stanu. Zakończ transakcję przed wywołaniem API."""
    init_db()
    with get_session() as s:
        s.execute(text("BEGIN IMMEDIATE"))
        if s.scalar(_last_entry(action, target).with_only_columns(AuditRecord.id)) != previous:
            return False
        s.add(
            AuditRecord(
                actor=_actor.get(),
                action=action,
                target=target,
                outcome="pending",
                detail=json.dumps(detail or {}, ensure_ascii=False),
            )
        )
        s.commit()
        return True
