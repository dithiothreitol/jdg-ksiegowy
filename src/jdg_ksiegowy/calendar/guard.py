"""Jedna synchronizacja zapisująca na wspólny plik stanu kalendarza."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from jdg_ksiegowy.calendar.gcal import GCalConflictError, GCalError
from jdg_ksiegowy.config import settings


@contextmanager
def calendar_writer() -> Iterator[None]:
    # Zostaw plik na miejscu. Usunięcie go po zwolnieniu blokady pozwoliłoby
    # innemu procesowi otworzyć nowy plik, gdy poprzedni jest już znów zajęty.
    state = Path(settings.calendar.state_path).resolve()
    path = state.with_name(state.name + ".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        raise GCalError(f"Nie można otworzyć pliku blokady kalendarza {path}.") from exc

    with handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (PermissionError, BlockingIOError) as exc:
            raise GCalConflictError(
                "Trwa inna synchronizacja kalendarza. Poczekaj na jej zakończenie."
            ) from exc
        except OSError as exc:
            raise GCalError(f"Nie można zablokować pliku {path}.") from exc
        # Zamknięcie uchwytu zwalnia blokadę również po wyjątku lub zakończeniu procesu.
        yield
