"""Wybór kalendarza i współbieżność. Wyłącznie lokalne pliki i atrapa Google."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from jdg_ksiegowy.app import system
from jdg_ksiegowy.app.errors import ConflictError, ExternalServiceError
from jdg_ksiegowy.calendar.gcal import GCalClient
from jdg_ksiegowy.calendar.guard import calendar_writer
from jdg_ksiegowy.config import settings
from tests.test_calendar_sync import TODAY


@pytest.fixture
def calendar(tmp_path, monkeypatch, isolated_db):
    cfg = settings.calendar
    state = tmp_path / "calendar.json"
    monkeypatch.setattr(cfg, "state_path", str(state))
    monkeypatch.setattr(cfg, "calendar_name", "Test")
    monkeypatch.setattr(cfg, "calendar_id", "")
    monkeypatch.setattr(cfg, "enabled", True)
    monkeypatch.setattr(cfg, "credentials_path", "synthetic.json")
    service = Mock()
    monkeypatch.setattr(GCalClient, "_build_service", lambda self: service)
    service.calendarList().list().execute.return_value = {"items": []}
    service.calendars().insert().execute.return_value = {"id": "new"}
    service.events().list().execute.return_value = {"items": []}
    service.reset_mock()
    return state, service


@pytest.mark.parametrize("dry_run", [True, False])
def test_same_name_on_another_page_blocks_sync(calendar, dry_run):
    state, service = calendar
    service.calendarList().list().execute.side_effect = [
        {"items": [{"id": "a", "summary": "Test"}], "nextPageToken": "more"},
        {"items": [{"id": "b", "summary": "Test"}]},
    ]
    with pytest.raises(ConflictError, match="GCAL_CALENDAR_ID"):
        system.calendar_sync(today=TODAY, dry_run=dry_run)
    assert not state.exists()
    service.events.assert_not_called()
    service.calendars.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
def test_lost_calendar_access_does_not_change_binding(calendar, status):
    state, service = calendar
    state.write_text('{"calendar_id":"old"}', encoding="utf-8")
    service.calendars().get().execute.side_effect = HttpError(Response({"status": status}), b"{}")
    with pytest.raises(ConflictError, match="GCAL_CALENDAR_ID"):
        system.calendar_sync(today=TODAY)
    assert json.loads(state.read_text()) == {"calendar_id": "old"}
    service.calendarList.assert_not_called()
    service.events.assert_not_called()
    service.calendars().insert.assert_not_called()


@pytest.mark.parametrize("data", ["{", "[]", "{}", '{"calendar_id":" "}', '{"calendar_id":42}'])
def test_corrupt_state_never_enables_automatic_creation(calendar, data):
    state, service = calendar
    state.write_text(data, encoding="utf-8")
    with pytest.raises(ConflictError, match="GCAL_CALENDAR_ID"):
        system.calendar_sync(today=TODAY)
    assert state.read_text() == data
    assert not service.mock_calls


def test_first_preview_shows_changes_without_creating_calendar_or_state(calendar):
    state, service = calendar
    result = system.calendar_sync(today=TODAY, dry_run=True)
    assert result.calendar_missing and len(result.created) == 3
    service.calendars.assert_not_called()
    service.events.assert_not_called()
    assert not state.exists() and not state.with_name(state.name + ".lock").exists()
    live = system.calendar_sync(today=TODAY)
    assert not live.calendar_missing and live.created == result.created
    assert service.calendars().insert.call_count == 1
    assert json.loads(state.read_text()) == {"calendar_id": "new"}


def test_preview_and_conflict_in_cli_and_mcp(calendar, monkeypatch):
    from jdg_ksiegowy.cli import mcp_server
    from jdg_ksiegowy.cli.output import STATE
    from tests.test_cli import jdg

    monkeypatch.setattr(STATE, "json", None)
    _, service = calendar
    tools = mcp_server.tool_defs()

    def run_both():
        code, result = jdg("calendar", "sync", "--dry-run", "--on", TODAY.isoformat())
        mcp = mcp_server.call(tools, "calendar_sync", {"dry_run": True, "on": TODAY.isoformat()})
        assert result == mcp
        return code, result

    code, preview = run_both()
    assert code == 0 and preview["data"]["calendar_missing"] is True
    service.calendarList().list().execute.return_value = {
        "items": [{"id": "a", "summary": "Test"}, {"id": "b", "summary": "Test"}]
    }
    code, refusal = run_both()
    assert code == 1 and refusal["error"]["code"] == "CONFLICT"
    assert refusal["error"]["retryable"] is False
    service.events.assert_not_called()


def test_binding_write_error_stops_before_events(calendar, monkeypatch):
    state, service = calendar
    replace = Path.replace

    def fail_state_write(src, target):
        if target == state:
            raise PermissionError("test")
        return replace(src, target)

    monkeypatch.setattr(Path, "replace", fail_state_write)
    with pytest.raises(ConflictError, match="GCAL_CALENDAR_ID=new"):
        system.calendar_sync(today=TODAY)
    assert not state.exists()
    service.events.assert_not_called()
    assert service.calendars().insert.call_count == 1


def test_explicit_id_takes_precedence_without_changing_saved_id(calendar, monkeypatch):
    state, service = calendar
    state.write_text('{"calendar_id":"old"}', encoding="utf-8")
    monkeypatch.setattr(settings.calendar, "calendar_id", "chosen")
    system.calendar_sync(today=TODAY)
    service.calendarList.assert_not_called()
    service.calendars.assert_not_called()
    assert service.events().list.call_args.kwargs["calendarId"] == "chosen"
    assert json.loads(state.read_text()) == {"calendar_id": "old"}


def test_duplicate_page_entry_with_same_id_is_one_calendar(calendar):
    state, service = calendar
    item = {"id": "chosen", "summary": "Test"}
    service.calendarList().list().execute.side_effect = [
        {"items": [item], "nextPageToken": "more"},
        {"items": [item]},
    ]
    system.calendar_sync(today=TODAY)
    assert json.loads(state.read_text()) == {"calendar_id": "chosen"}
    service.calendars.assert_not_called()


def test_api_error_does_not_leak_lock_or_create_replacement(calendar):
    state, service = calendar
    state.write_text('{"calendar_id":"old"}', encoding="utf-8")
    service.calendars().get().execute.side_effect = [
        HttpError(Response({"status": 503}), b"{}"),
        {"id": "old"},
    ]
    with pytest.raises(ExternalServiceError):
        system.calendar_sync(today=TODAY)
    service.events.assert_not_called()
    assert len(system.calendar_sync(today=TODAY).created) == 3
    service.calendars().insert.assert_not_called()


def test_os_releases_calendar_lock_after_abrupt_process_exit(calendar):
    state, _ = calendar
    script = """
import os, sys
from jdg_ksiegowy.calendar.guard import calendar_writer
from jdg_ksiegowy.calendar.gcal import GCalConflictError
from jdg_ksiegowy.config import settings
settings.calendar.state_path = sys.argv[1]
try:
    with calendar_writer():
        os._exit(21)
except GCalConflictError:
    os._exit(22)
"""
    cmd = [sys.executable, "-c", script, str(state)]
    with calendar_writer():
        assert subprocess.run(cmd, timeout=30).returncode == 22
    assert subprocess.run(cmd, timeout=30).returncode == 21
    with calendar_writer():
        pass


def test_concurrent_writer_stops_before_contacting_google(calendar):
    state, service = calendar
    entered, finish = Event(), Event()

    def wait_for_second_writer():
        entered.set()
        assert finish.wait(20)
        return {"items": []}

    service.events().list().execute.side_effect = wait_for_second_writer
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(system.calendar_sync, today=TODAY)
        try:
            assert entered.wait(20)
            service.events().list().execute.side_effect = None
            with pytest.raises(ConflictError, match="synchronizacja"):
                system.calendar_sync(today=TODAY)
        finally:
            finish.set()
        assert len(first.result().created) == 3
    assert service.events().list().execute.call_count == 1
    assert service.events().insert.call_count == 3
    assert json.loads(state.read_text()) == {"calendar_id": "new"}
