"""Spójność kopii SQLite z dokumentami i odtwarzanie w nowym katalogu danych."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sqlite3
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath

from cryptography.fernet import Fernet, InvalidToken

from jdg_ksiegowy.app.errors import AppError, ConflictError
from jdg_ksiegowy.config import settings

DB = "jdg_ksiegowy.db"
MANIFEST = "manifest.json"
FOLDERS = ("upo", "faktury", "jpk", "mf_cert", "zus", "expenses_xml", "attachments")
# Wyłącznie pola wskazujące dokumenty. Nie wykonujemy SQL pochodzącego z manifestu.
REFERENCES = (
    ("invoices", "xml_path", "xml_sha256"),
    ("invoices", "docx_path", None),
    ("invoices", "ksef_upo_path", None),
    ("filings", "file_path", "sha256"),
    ("filings", "upo_path", None),
    ("expenses", "file_path", None),
)


def _references(db: sqlite3.Connection) -> Iterator[tuple[str, str, str | int, str, str | None]]:
    for table, field, checksum in REFERENCES:
        query = f"SELECT id, {field}, {checksum or 'NULL'} FROM {table}"
        for key, path, digest in db.execute(query):
            if not path:
                if digest or table == "filings" and field == "file_path":
                    raise ConflictError(f"Brak ścieżki dokumentu {table}.{field} dla wpisu {key}.")
                continue
            yield table, field, key, path, digest


def _documents(snapshot: Path, root: Path) -> tuple[dict[str, Path], dict[str, str]]:
    root = root.resolve()
    files = {DB: snapshot}
    paths: dict[str, str] = {}
    for name in FOLDERS:
        folder = root / name
        if folder.is_symlink():
            raise ConflictError(f"Katalog dokumentów jest dowiązaniem: {folder}")
        for path in folder.rglob("*"):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ConflictError(f"Nie można archiwizować dowiązania: {path}")
            if path.is_file():
                files[path.relative_to(root).as_posix()] = path
    missing: list[str] = []
    with closing(sqlite3.connect(snapshot)) as db:
        for table, field, key, raw, _ in _references(db):
            source = Path(raw).resolve()
            if not source.is_file():
                missing.append(f"{table}.{field} [{key}] {raw}")
                continue
            if source.is_relative_to(root) and source.relative_to(root).parts[0] in FOLDERS:
                member = source.relative_to(root).as_posix()
            elif settings.backup_documents_dir and source.is_relative_to(
                Path(settings.backup_documents_dir).expanduser().resolve()
            ):
                tag = hashlib.sha256(str(source).encode()).hexdigest()
                member = f"attachments/{tag}/{source.name}"
            else:
                raise ConflictError(
                    f"Dokument poza katalogami kopii: {raw}",
                    hint="Wskaż katalog dowodów przez BACKUP_DOCUMENTS_DIR lub przenieś dokument.",
                )
            files[member] = source
            paths[raw] = member
    if missing:
        raise ConflictError(f"Brak dokumentu {missing[0]}", details={"missing": missing})
    return files, paths


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


def make_archive(database: Path, root: Path) -> bytes:
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / DB
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("VACUUM INTO ?", (str(snapshot),))
        files, paths = _documents(snapshot, root)
        hashes = {}
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, file in files.items():
                content = file.read_bytes()
                hashes[name] = hashlib.sha256(content).hexdigest()
                _add(tar, name, content)
            manifest = {"version": 1, "sha256": hashes, "paths": paths}
            _add(tar, MANIFEST, json.dumps(manifest, sort_keys=True).encode())
    return buf.getvalue()


def _unpack(blob: bytes, fernet: Fernet, folder: Path) -> dict:
    with tarfile.open(fileobj=io.BytesIO(fernet.decrypt(blob)), mode="r:gz") as tar:
        hashes = {}
        manifest = None
        for item in tar:
            name = item.name
            path = PurePosixPath(name)
            if (
                not item.isfile()
                or not path.parts
                or path.is_absolute()
                or PureWindowsPath(name).drive
                or "\\" in name
                or ".." in path.parts
                or path.as_posix() != name
                or ":" in name
                or (name not in (DB, MANIFEST) and path.parts[0] not in FOLDERS)
            ):
                raise ConflictError("Niedozwolony wpis w archiwum.")
            stream = tar.extractfile(item)
            if stream is None:
                raise ConflictError("Nie można odczytać dokumentu z archiwum.")
            with stream:
                content = stream.read()
            if name == MANIFEST:
                if manifest is not None:
                    raise ConflictError("Powtórzony manifest kopii.")
                manifest = json.loads(content)
                continue
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                out.write(content)
            hashes[name] = hashlib.sha256(target.read_bytes()).hexdigest()
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ConflictError("Kopia nie ma manifestu wersji 1. Użyj procedury dla starszych kopii.")
    if (
        DB not in hashes
        or hashes != manifest.get("sha256")
        or not isinstance(manifest.get("paths"), dict)
    ):
        raise ConflictError("Pliki kopii są niezgodne z manifestem.")
    return manifest


def _verify_database(folder: Path, manifest: dict, destination: Path | None) -> None:
    with closing(sqlite3.connect(folder / DB)) as db, db:
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ConflictError("Baza w kopii jest niespójna.")
        for table, field, key, raw, digest in list(_references(db)):
            member = manifest["paths"].get(raw)
            if not isinstance(member, str) or member == DB or member not in manifest["sha256"]:
                raise ConflictError(f"Brak dokumentu {table}.{field} dla wpisu {key} w kopii.")
            if digest and digest != manifest["sha256"][member]:
                raise ConflictError(f"Niezgodny skrót dokumentu {table}.{field} dla wpisu {key}.")
            if destination is not None:
                db.execute(
                    f"UPDATE {table} SET {field} = ? WHERE id = ?", (str(destination / member), key)
                )


def verify_or_restore(blob: bytes, fernet: Fernet, destination: Path | None = None) -> None:
    """Weryfikacja bez publikacji albo publikacja w nowym katalogu po zmianie ścieżek."""
    parent = None
    if destination is not None:
        if destination.is_symlink() or destination.exists():
            raise ConflictError("Wybierz nowy, nieistniejący katalog danych do odtworzenia.")
        destination = destination.resolve()
        parent = destination.parent
        parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        folder = Path(tmp) / "data"
        folder.mkdir(mode=0o700)
        manifest = _unpack(blob, fernet, folder)
        _verify_database(folder, manifest, destination)
        if destination is not None:
            folder.rename(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description="Odtwórz kopię JDG do nowego katalogu danych.")
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        verify_or_restore(
            args.archive.read_bytes(), Fernet(settings.backup_key.encode()), args.destination
        )
    except InvalidToken:
        parser.error("Nieprawidłowy klucz lub uszkodzone archiwum.")
    except (AppError, OSError, ValueError, tarfile.TarError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
