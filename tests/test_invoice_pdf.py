"""Testy konwersji DOCX -> PDF (mock subprocess)."""

from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
import pytest


@pytest.fixture
def pdf_module():
    from jdg_ksiegowy.invoice import pdf

    return pdf


def test_raises_when_docx_missing(pdf_module, tmp_path):
    with pytest.raises(FileNotFoundError):
        pdf_module.docx_to_pdf(tmp_path / "missing.docx")


def test_raises_when_libreoffice_not_found(pdf_module, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module.settings, "libreoffice_bin", "")
    docx = tmp_path / "f.docx"
    docx.write_bytes(b"PK")  # fake DOCX

    with patch.object(pdf_module.shutil, "which", return_value=None):
        with pytest.raises(pdf_module.PDFConversionError, match="LibreOffice nie znaleziony"):
            pdf_module.docx_to_pdf(docx)


def test_uses_libreoffice_bin_override(pdf_module, tmp_path, monkeypatch):
    fake_bin = tmp_path / "soffice"
    fake_bin.write_text("#!/bin/bash\nexit 0\n")
    monkeypatch.setattr(pdf_module.settings, "libreoffice_bin", str(fake_bin))

    docx = tmp_path / "f.docx"
    docx.write_bytes(b"PK")

    with patch.object(pdf_module.subprocess, "run") as run_mock:
        run_mock.return_value.returncode = 0
        run_mock.return_value.stdout = ""
        run_mock.return_value.stderr = ""

        def produce(args, **kw):
            output = Path(args[args.index("--outdir") + 1])
            assert output != tmp_path and not list(output.iterdir())
            source = Path(args[-1])
            assert source != docx and source.read_bytes() == b"PK"
            doc = pdfium.PdfDocument.new()
            doc.new_page(200, 200)
            doc.save(str(output / source.with_suffix(".pdf").name))
            doc.close()
            return run_mock.return_value

        run_mock.side_effect = produce

        result = pdf_module.docx_to_pdf(docx)

    assert result == (tmp_path / "f.pdf").resolve()
    assert result.read_bytes().startswith(b"%PDF-")
    assert run_mock.call_args.args[0][0] == str(fake_bin)


@pytest.mark.parametrize("invalid", [b"", b"%PDF-1.4 truncated", b"%PDF-1.4 junk %%EOF"])
def test_rejects_bad_pdf_without_replacing_existing_file(
    pdf_module, tmp_path, monkeypatch, invalid
):
    docx = tmp_path / "doc.docx"
    docx.write_bytes(b"PK")
    old = docx.with_suffix(".pdf")
    old.write_bytes(b"previous")
    monkeypatch.setattr(pdf_module, "_find_soffice", lambda: "mock")
    with patch.object(pdf_module.subprocess, "run") as run_mock:

        def produce(args, **kw):
            (Path(args[args.index("--outdir") + 1]) / "invoice.pdf").write_bytes(invalid)
            return run_mock.return_value

        run_mock.return_value.returncode = 0
        run_mock.side_effect = produce
        with pytest.raises(pdf_module.PDFConversionError):
            pdf_module.docx_to_pdf(docx)
    assert old.read_bytes() == b"previous"


def test_raises_when_soffice_returncode_nonzero(pdf_module, tmp_path, monkeypatch):
    fake_bin = tmp_path / "soffice"
    fake_bin.write_text("#!/bin/bash\nexit 1\n")
    monkeypatch.setattr(pdf_module.settings, "libreoffice_bin", str(fake_bin))

    docx = tmp_path / "f.docx"
    docx.write_bytes(b"PK")

    with patch.object(pdf_module.subprocess, "run") as run_mock:
        run_mock.return_value.returncode = 1
        run_mock.return_value.stdout = ""
        run_mock.return_value.stderr = "error parsing"

        with pytest.raises(pdf_module.PDFConversionError, match="exit 1"):
            pdf_module.docx_to_pdf(docx)
