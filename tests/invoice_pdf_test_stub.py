"""Disk-backed invoice PDF stub for payment capture tests (matches production is_file check)."""

from __future__ import annotations

from pathlib import Path

_STUB_PDF_BYTES = b"%PDF-1.4\n%stub\n%%EOF\n"


def write_stub_invoice_pdf(directory: Path, *, name: str = "invoice.pdf") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(_STUB_PDF_BYTES)
    return str(path)


def patch_render_invoice_pdf_to_tmp(monkeypatch, tmp_path: Path) -> str:
    """Monkeypatch InvoicePdfService.render_invoice_pdf to return a real file under tmp_path."""
    pdf_path = write_stub_invoice_pdf(tmp_path)

    def _render(self, payload):  # noqa: ANN001, ARG001
        return pdf_path

    monkeypatch.setattr("services.invoice_service.InvoicePdfService.render_invoice_pdf", _render)
    return pdf_path