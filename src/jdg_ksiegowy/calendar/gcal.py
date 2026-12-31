"""Klient Google Calendar API — app-native OAuth (refresh token, headless).

Lazy import bibliotek google (jak ksef2 w ksef/client.py), zeby brak zaleznosci
nie wywracal importu reszty aplikacji. Uwierzytelnianie: refresh token zapisany
przez calendar.auth_setup do `GCAL_TOKEN_PATH`.

Idempotencja: wlasne wydarzenia oznaczamy extendedProperties.private:
  jdg_managed=1, jdg_key=<stabilny klucz>
Dzieki temu reconcile dotyka WYLACZNIE wydarzen utworzonych przez aplikacje.
"""

from __future__ import annotations

import json
import tempfile
from datetime import date, timedelta
from pathlib import Path

from jdg_ksiegowy.config import settings

SCOPES = ["https://www.googleapis.com/auth/calendar"]
MANAGED_FLAG = "jdg_managed"
KEY_PROP = "jdg_key"


class GCalError(RuntimeError):
    """Blad konfiguracji / uwierzytelniania Google Calendar."""


class GCalConflictError(GCalError):
    """Zapis wymaga rozstrzygnięcia stanu lokalnego lub wyboru kalendarza."""


class GCalClient:
    """Cienki wrapper na Google Calendar API v3."""

    def __init__(self):
        self.cfg = settings.calendar
        self._service = None

    def _build_service(self):
        if self._service is not None:
            return self._service
        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError as e:
            raise GCalError(
                "Brak bibliotek Google. Zainstaluj: pip install "
                "google-api-python-client google-auth google-auth-oauthlib"
            ) from e

        token_path = Path(self.cfg.token_path)
        if not token_path.exists():
            raise GCalError(
                f"Brak tokenu OAuth ({token_path}). Uruchom: "
                "python -m jdg_ksiegowy.calendar.auth_setup"
            )

        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if not creds.valid:
            reauth = GCalError(
                "Token OAuth nieważny/odwołany — uruchom ponownie "
                "python -m jdg_ksiegowy.calendar.auth_setup"
            )
            if not (creds.expired and creds.refresh_token):
                raise reauth
            from google.auth.exceptions import RefreshError

            # Klient OAuth w trybie "Testing" traci refresh token po 7 dniach.
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise reauth from e
            token_path.write_text(creds.to_json(), encoding="utf-8")
        self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    # --- kalendarz ---

    def ensure_calendar(self, *, create: bool = True) -> str | None:
        """Zwroc id kalendarza `GCAL_CALENDAR_NAME`; utworz jesli nie istnieje.

        Kolejnosc zrodel id: config.calendar_id -> data/gcal_state.json -> wyszukanie
        po nazwie -> utworzenie. Wynik persystowany do state_path.
        `create=False` (dry-run) zwraca None, jeśli trzeba utworzyć kalendarz.
        """
        if self.cfg.calendar_id:
            return self.cfg.calendar_id
        cached = self._cached_id()
        service = self._build_service()
        if cached:
            self._check_calendar(service, cached)
            return cached

        name = self.cfg.calendar_name
        page_token = None
        matches: set[str] = set()
        while True:
            resp = service.calendarList().list(pageToken=page_token).execute()
            for item in resp.get("items", []):
                if item.get("summary") == name:
                    if not isinstance(item.get("id"), str) or not item["id"].strip():
                        raise GCalConflictError(
                            "Brak ID kalendarza na liście Google. Ustaw GCAL_CALENDAR_ID."
                        )
                    matches.add(item["id"])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        if len(matches) > 1:
            raise GCalConflictError(
                f"Kilka kalendarzy ma nazwę '{name}'. Wskaż właściwy przez GCAL_CALENDAR_ID."
            )
        if matches:
            calendar_id = matches.pop()
            if create:
                self._write_state(calendar_id)
            return calendar_id
        if not create:
            return None
        created = (
            service.calendars()
            .insert(body={"summary": name, "timeZone": self.cfg.timezone})
            .execute()
        )
        self._write_state(created["id"])
        return created["id"]

    @staticmethod
    def _check_calendar(service, calendar_id: str) -> None:
        """Brak dostępu nie upoważnia do zmiany powiązania ani tworzenia kalendarza."""
        from googleapiclient.errors import HttpError

        try:
            service.calendars().get(calendarId=calendar_id).execute()
        except HttpError as e:
            if e.resp.status in (403, 404):
                raise GCalConflictError(
                    "Zapisany kalendarz jest niedostępny. Sprawdź konto i uprawnienia "
                    "lub wskaż właściwy kalendarz przez GCAL_CALENDAR_ID."
                ) from e
            raise

    def _cached_id(self) -> str | None:
        p = Path(self.cfg.state_path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, OSError) as exc:
            raise GCalConflictError(
                f"Nie można odczytać {p}. Sprawdź plik lub ustaw GCAL_CALENDAR_ID."
            ) from exc
        calendar_id = data.get("calendar_id") if isinstance(data, dict) else None
        if not isinstance(calendar_id, str) or not calendar_id.strip():
            raise GCalConflictError(f"Nieprawidłowy identyfikator w {p}. Ustaw GCAL_CALENDAR_ID.")
        return calendar_id

    def _write_state(self, calendar_id: str) -> None:
        p = Path(self.cfg.state_path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            # Podgląd nie pobiera blokady zapisu i nie może odczytać fragmentu JSON.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=p.parent, delete_on_close=False
            ) as tmp:
                json.dump({"calendar_id": calendar_id}, tmp)
                tmp.close()
                Path(tmp.name).replace(p)
        except OSError as exc:
            raise GCalConflictError(
                f"Nie udało się zapisać powiązania w {p}. Sprawdź kalendarz w Google "
                f"i przed ponowieniem ustaw GCAL_CALENDAR_ID={calendar_id}."
            ) from exc

    # --- wydarzenia ---

    def list_managed_events(self, calendar_id: str) -> list[dict]:
        """Wszystkie wydarzenia utworzone przez aplikacje (jdg_managed=1)."""
        service = self._build_service()
        events: list[dict] = []
        page_token = None
        while True:
            resp = (
                service.events()
                .list(
                    calendarId=calendar_id,
                    privateExtendedProperty=f"{MANAGED_FLAG}=1",
                    showDeleted=False,
                    maxResults=2500,
                    pageToken=page_token,
                )
                .execute()
            )
            events.extend(resp.get("items", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return events

    def upsert_event(
        self,
        calendar_id: str,
        *,
        key: str,
        summary: str,
        day: date,
        description: str,
        existing_event_id: str | None = None,
    ) -> str:
        """Utworz lub zaktualizuj wydarzenie calodniowe. Zwraca 'created'|'updated'."""
        service = self._build_service()
        days_before = self.cfg.reminder_days_before
        body = {
            "summary": summary,
            "description": description,
            "start": {"date": day.isoformat()},
            "end": {"date": (day + timedelta(days=1)).isoformat()},
            "extendedProperties": {"private": {MANAGED_FLAG: "1", KEY_PROP: key}},
            "reminders": {
                "useDefault": False,
                "overrides": [
                    {"method": "popup", "minutes": days_before * 24 * 60},
                    {"method": "popup", "minutes": 0},
                ],
            },
        }
        if existing_event_id:
            service.events().patch(
                calendarId=calendar_id, eventId=existing_event_id, body=body
            ).execute()
            return "updated"
        service.events().insert(calendarId=calendar_id, body=body).execute()
        return "created"

    def delete_event(self, calendar_id: str, event_id: str) -> None:
        service = self._build_service()
        service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
