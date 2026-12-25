"""Trusted GMS invoice PDF retrieval (Broadcast W6)."""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy.orm import Session

from core.roles import UserRole
from schemas.gms_members_integration import GmsInvoicePdfRequest
from services.gms_members_integration_service import GmsMembersIntegrationAuthError
from services.invoice_service import InvoiceNotFoundError, InvoiceService

_PDF_SIGNATURE = b"%PDF-"
_PDF_MAX_BYTES = 10 * 1024 * 1024


def _sanitize_filename(invoice_id: int, invoice_number: str | None) -> str:
    base = (invoice_number or f"invoice-{invoice_id}").strip()
    if not base.lower().endswith(".pdf"):
        base = f"{base}.pdf"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not safe.lower().endswith(".pdf"):
        safe = f"{safe}.pdf"
    return safe[:128]


def _validate_pdf_bytes(payload: bytes) -> None:
    if not payload:
        raise InvoiceNotFoundError("Invoice PDF is empty")
    if len(payload) > _PDF_MAX_BYTES:
        raise InvoiceNotFoundError("Invoice PDF exceeds maximum allowed size")
    if not payload.startswith(_PDF_SIGNATURE):
        raise InvoiceNotFoundError("Invoice PDF content is not valid")


def _read_pdf_file(pdf_path: Path) -> bytes:
    if not pdf_path.is_file():
        raise InvoiceNotFoundError("Invoice PDF is not available")
    try:
        size = pdf_path.stat().st_size
    except OSError as exc:
        raise InvoiceNotFoundError("Invoice PDF is not available") from exc
    if size > _PDF_MAX_BYTES:
        raise InvoiceNotFoundError("Invoice PDF exceeds maximum allowed size")
    if size == 0:
        raise InvoiceNotFoundError("Invoice PDF is empty")
    try:
        content = pdf_path.read_bytes()
    except OSError as exc:
        raise InvoiceNotFoundError("Invoice PDF is not available") from exc
    if len(content) > _PDF_MAX_BYTES:
        raise InvoiceNotFoundError("Invoice PDF exceeds maximum allowed size")
    _validate_pdf_bytes(content)
    return content


def invoice_pdf_for_gms(
    db: Session,
    *,
    payload: GmsInvoicePdfRequest,
    expected_organization_slug: str,
) -> tuple[bytes, str]:
    """
    Trust boundary: one Vyon deployment ↔ one configured ``gms_organization_slug`` (HMAC).

    GMS tenant ``organization_id`` is enforced on the GMS side before this call; it is not
    re-validated here because Vyon has no authoritative multi-tenant org UUID map.
    """
    expected = expected_organization_slug.strip().lower()
    provided = payload.gms_organization_slug.strip().lower()
    if not expected or provided != expected:
        raise GmsMembersIntegrationAuthError()

    service = InvoiceService(db, viewer_role=UserRole.SUPER_ADMIN.value)
    invoice = service.repo.get_invoice_by_id(payload.invoice_id)
    if invoice is None:
        raise InvoiceNotFoundError("Invoice not found")

    if int(invoice.member_id) != int(payload.member_id):
        raise GmsMembersIntegrationAuthError()
    if int(invoice.subscription_id) != int(payload.subscription_id):
        raise GmsMembersIntegrationAuthError()

    try:
        path = service.get_invoice_pdf_path(payload.invoice_id)
    except InvoiceNotFoundError as exc:
        raise InvoiceNotFoundError(str(exc)) from exc

    content = _read_pdf_file(Path(path))
    filename = _sanitize_filename(invoice.id, invoice.invoice_number)
    return content, filename