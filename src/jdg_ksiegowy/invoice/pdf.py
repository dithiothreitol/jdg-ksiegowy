"""Konwersja DOCX -> PDF przez LibreOffice headless.

LibreOffice jest cross-platform, darmowy i nie wymaga Worda. Na Oracle Cloud
(ARM) dziala z paczki `libreoffice`. Alternatywy (Word / docx2pdf) wymagaja
MS Office i nie nadaja sie do serwera.

Wymagania:
- LibreOffice >= 7.x
- `soffice` albo `libreoffice` w PATH (lub ustaw LIBREOFFICE_BIN w .env)
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import pypdfium2 as pdfium

from jdg_ksiegowy.config import settings


class PDFConversionError(Exception):
    """LibreOffice nie zdolal skonwertowac dokumentu."""


def _find_soffice() -> str:
    """Zwroc sciezke do `soffice` (linux/mac) lub `soffice.exe` (windows)."""
    override = settings.libreoffice_bin
    if override and Path(override).exists():
        return override
    for cmd in ("soffice", "libreoffice", "soffice.exe"):
        found = shutil.which(cmd)
        if found:
            return found
    raise PDFConversionError(
        "LibreOffice nie znaleziony. Zainstaluj (libreoffice package) "
        "albo ustaw LIBREOFFICE_BIN w .env."
    )


def render_pdf(docx: bytes) -> bytes:
    """Osobny katalog i profil dla każdej konwersji zatwierdzonych bajtów."""
    soffice = _find_soffice()
    try:
        with tempfile.TemporaryDirectory(prefix="jdg-pdf-") as directory:
            work = Path(directory)
            source = work / "invoice.docx"
            source.write_bytes(docx)
            output = work / "out"
            output.mkdir()
            result = subprocess.run(
                [
                    soffice,
                    f"-env:UserInstallation={(work / 'profile').as_uri()}",
                    "--headless",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(output),
                    str(source),
                ],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=120,
            )
            if result.returncode != 0:
                reason = result.stderr.strip() or result.stdout.strip()
                raise PDFConversionError(f"soffice exit {result.returncode}: {reason}")
            path = output / "invoice.pdf"
            if not path.is_file() or path.is_symlink():
                raise PDFConversionError("LibreOffice nie utworzył nowego pliku PDF.")
            data = path.read_bytes()
            if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
                raise PDFConversionError("Niepełny lub niepoprawny plik PDF.")
            with pdfium.PdfDocument(data) as document:
                if not len(document):
                    raise PDFConversionError("Wygenerowany PDF nie ma stron.")
                for i in range(len(document)):
                    document[i].close()
            return data
    except (OSError, subprocess.TimeoutExpired, pdfium.PdfiumError) as exc:
        raise PDFConversionError(f"Błąd konwersji lub odczytu PDF: {exc}") from exc


def docx_to_pdf(docx_path: Path, output_dir: Path | None = None) -> Path:
    """Opublikuj plik wyłącznie po udanej konwersji i sprawdzeniu wszystkich stron."""
    data = render_pdf(docx_path.read_bytes())
    directory = (output_dir or docx_path.parent).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (docx_path.stem + ".pdf")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / target.name
        staged.write_bytes(data)
        staged.replace(target)
    return target
