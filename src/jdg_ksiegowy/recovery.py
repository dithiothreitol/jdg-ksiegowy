"""Lokalne uzgodnienie niepewnej wysyłki po ręcznym potwierdzeniu braku przyjęcia.

Bez dostępu do sieci. Przed odblokowaniem zatrzymaj procesy wysyłające dokument.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from typing import Any

from sqlalchemy import select

from jdg_ksiegowy.app.confirm import confirmation_token, sha256_hex
from jdg_ksiegowy.config import settings
from jdg_ksiegowy.invoice.models import InvoiceStatus
from jdg_ksiegowy.registry.db import AuditRecord, FilingRecord, InvoiceRecord, get_session, init_db
from jdg_ksiegowy.registry.repository import DUPLICATE_CODES, _lock_writes


def reconcile(service: str, target: str, confirmed_absent: str | None = None) -> dict[str, Any]:
    """Podgląd i potwierdzenie dotyczą konkretnej próby, środowiska i stanu."""
    init_db()
    with get_session() as s:
        if confirmed_absent is not None:
            _lock_writes(s)
        invoice = None
        filing = None
        state: dict[str, Any]
        if service == "ksef":
            env = settings.ksef.env
            invoice = s.scalar(select(InvoiceRecord).where(InvoiceRecord.number == target))
            if (
                not invoice
                or not invoice.ksef_attempt_id
                or invoice.ksef_number
                or invoice.ksef_env != env
            ):
                raise ValueError(f"Brak otwartej próby dla {target} w KSeF {env}.")
            state = {
                "attempt": invoice.ksef_attempt_id,
                "reference": invoice.ksef_reference,
                "sha256": invoice.xml_sha256,
                "sent_at": invoice.ksef_sent_at,
            }
        elif service == "jpk":
            env = settings.mf.env
            filing = s.get(FilingRecord, int(target))
            if not filing or filing.env != env or filing.status not in ("submitting", "uncertain"):
                raise ValueError(f"Brak niepewnej wysyłki nr {target} w MF {env}.")
            if filing.status_code in DUPLICATE_CODES:
                raise ValueError("MF zgłosiło duplikat. Uzgodnij pierwotną deklarację w MF.")
            state = {
                "form": filing.form,
                "request_id": filing.request_id,
                "year": filing.year,
                "month": filing.month,
                "status": filing.status,
                "reference": filing.reference_number,
                "sha256": filing.sha256,
                "created_at": filing.created_at,
                "updated_at": filing.updated_at,
            }
        else:
            raise ValueError("Wybierz ksef albo jpk.")

        action = f"{service}.confirm_absent"
        detail = json.dumps({"env": env, **state}, default=str, sort_keys=True)
        token = confirmation_token(action, target, sha256_hex(detail.encode()), env)
        if confirmed_absent is None:
            return {"target": target, **json.loads(detail), "token": token}
        if confirmed_absent != token:
            raise ValueError("Nieaktualne potwierdzenie. Sprawdź stan próby ponownie.")
        if invoice is not None:
            invoice.ksef_attempt_id = invoice.ksef_reference = invoice.ksef_env = None
            invoice.ksef_sent_at = None
            if invoice.status == InvoiceStatus.SENT_KSEF.value:
                invoice.status = InvoiceStatus.GENERATED.value
        if filing is not None:
            filing.status = "error"
            filing.updated_at = datetime.now()
            filing.error = "Operator potwierdził brak przyjęcia dokumentu."
        s.add(AuditRecord(actor="cli", action=action, target=target, outcome="ok", detail=detail))
        s.commit()
        return {"target": target, "env": env, "released": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("ksef", "jpk"))
    parser.add_argument("target", help="Numer faktury albo lokalne ID wysyłki JPK.")
    parser.add_argument("--confirmed-absent", metavar="TOKEN", help="Potwierdzam brak przyjęcia.")
    args = parser.parse_args()
    try:
        result = reconcile(args.service, args.target, args.confirmed_absent)
    except ValueError as exc:
        parser.error(str(exc))
    if "token" in result:
        print("Zatrzymaj wysyłki i potwierdź brak przyjęcia w usłudze przed odblokowaniem.")
        print("Sam brak wyniku wyszukiwania nie wystarcza.")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
