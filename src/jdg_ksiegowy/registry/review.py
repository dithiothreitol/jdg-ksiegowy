"""Uzgodnienie duplikatów wpłat przed migracją 0007 i źródeł zakupów po niej."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any


def _revision(db: sqlite3.Connection) -> str:
    versions = [row[0] for row in db.execute("SELECT version_num FROM alembic_version")]
    if versions not in (["0006"], ["0007"], ["0008"]):
        raise ValueError("Uzgodnienie wymaga schematu 0006, 0007 lub 0008.")
    return versions[0]


def _duplicates(db: sqlite3.Connection, path: Path) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT id, type, year, month, amount AS amount_grosze, due_date, paid, paid_at, "
        "created_at FROM tax_payments WHERE (type, year, month) IN "
        "(SELECT type, year, month FROM tax_payments GROUP BY type, year, month "
        "HAVING count(*) > 1) ORDER BY year, month, type, id"
    )
    result: list[dict[str, Any]] = []
    for _, group in groupby(rows, key=itemgetter("type", "year", "month")):
        entries = [dict(row) for row in group]
        snapshot = json.dumps([str(path), entries], sort_keys=True).encode()
        token = sha256(snapshot).hexdigest()
        result.extend({**entry, "group_token": token} for entry in entries)
    return result


def report(path: Path) -> dict[str, Any]:
    """Odczyt bez uruchamiania migracji i bez tworzenia brakującej bazy."""
    path = path.resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        revision = _revision(db)
        unknown = "SELECT id, ksef_number, issue_date FROM expenses WHERE ksef_number IS NOT NULL"
        if revision in ("0007", "0008"):
            unknown += " AND ksef_env IS NULL"
        payments = _duplicates(db, path)
        expenses = [dict(row) for row in db.execute(unknown + " ORDER BY id")]
        return {
            "schema_version": revision,
            "reconciled": revision in ("0007", "0008") and not payments and not expenses,
            "duplicate_payments": payments,
            "unknown_expenses": expenses,
        }


def keep_payment(path: Path, payment_id: int, token: str) -> None:
    """Zachowaj jeden potwierdzony wpis. Zarchiwizuj oryginały w tej samej transakcji."""
    path = path.resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        if _revision(db) != "0006":
            raise ValueError("Duplikaty wpłat można uzgadniać tylko przed migracją 0007.")
        group = [r for r in _duplicates(db, path) if r["group_token"] == token]
        if len(group) < 2 or not any(r["id"] == payment_id for r in group):
            raise ValueError("Nieaktualny raport lub błędny identyfikator wpłaty. Ponów kontrolę.")
        db.execute(
            "INSERT INTO audit_log (ts, actor, action, target, outcome, detail) "
            "VALUES (?, 'cli', 'tax.reconcile_duplicates', ?, 'ok', ?)",
            (
                datetime.now().isoformat(),
                str(payment_id),
                json.dumps({"kept_id": payment_id, "originals": group}),
            ),
        )
        removed = db.executemany(
            "DELETE FROM tax_payments WHERE id = ?",
            [(r["id"],) for r in group if r["id"] != payment_id],
        )
        if removed.rowcount != len(group) - 1:
            raise ValueError("Nie uzgodniono całej grupy wpłat. Wycofano zmiany.")


def assign(path: Path, expense_id: str, ksef_number: str, env: str) -> None:
    """Po migracji operator może raz wskazać potwierdzone źródło dokumentu."""
    if env not in ("prod", "test", "demo"):
        raise ValueError("Nieznane środowisko KSeF.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if _revision(db) not in ("0007", "0008"):
            raise ValueError("Przypisanie źródła wymaga migracji 0007.")
        changed = db.execute(
            "UPDATE expenses SET ksef_env = ? WHERE id = ? AND ksef_number = ? "
            "AND ksef_env IS NULL",
            (env, expense_id, ksef_number),
        )
        if changed.rowcount != 1:
            raise ValueError("Brak zgodnego zakupu bez przypisanego środowiska.")
        db.execute(
            "INSERT INTO audit_log (ts, actor, action, target, outcome, detail) "
            "VALUES (?, 'cli', 'expense.assign_env', ?, 'ok', ?)",
            (
                datetime.now().isoformat(),
                expense_id,
                json.dumps({"env": env, "number": ksef_number}),
            ),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--keep-payment",
        nargs=2,
        metavar=("ID", "GROUP_TOKEN"),
        help="Zachowaj wskazaną wpłatę i przenieś pozostałe wpisy z grupy do dziennika.",
    )
    actions.add_argument(
        "--check",
        action="store_true",
        help="Zwróć kod 1, jeśli brakuje migracji 0007 lub uzgodnienia danych.",
    )
    actions.add_argument(
        "--assign",
        nargs=3,
        metavar=("ID", "KSEF_NUMBER", "ENV"),
        help="Po sprawdzeniu dowodu przypisz zakup do test, demo albo prod.",
    )
    args = parser.parse_args()
    try:
        if args.assign:
            assign(args.database, *args.assign)
        elif args.keep_payment:
            payment_id, token = args.keep_payment
            keep_payment(args.database, int(payment_id), token)
        result = report(args.database)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.check and not result["reconciled"]:
            parser.exit(1)
    except (sqlite3.Error, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
