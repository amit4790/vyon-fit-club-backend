"""Stage membership welcome outbox after invoice PDF is persisted (first-ever only)."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from models.invoice import Invoice
from services.invoice_whatsapp_intent_service import resolve_trusted_organization_id
from services.membership_message_classification import (
    WELCOME,
    MembershipMessageClassificationError,
    classify_membership_message_class,
)
from services.membership_welcome_outbox_service import stage_membership_welcome_outbox_event


class MembershipWelcomeStagingError(Exception):
    """Welcome staging failed; invoice capture transaction must roll back."""


class MembershipWelcomeStagingConfigurationError(Exception):
    """Trusted organisation UUID missing when welcome staging was required."""


def stage_membership_welcome_after_invoice_pdf_if_first_ever(
    session: Session,
    *,
    member_id: int,
    subscription_id: int,
    invoice_id: int,
) -> UUID | None:
    """
    Stage at most one welcome outbox event per subscription after invoice PDF is ready.

    Call only from the successful invoice capture transaction (payment snapshot + PDF on disk).
    """
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        raise MembershipWelcomeStagingError("invoice_not_found")
    if invoice.member_id != member_id:
        raise MembershipWelcomeStagingError("invoice_member_mismatch")
    if invoice.subscription_id != subscription_id:
        raise MembershipWelcomeStagingError("invoice_subscription_mismatch")

    pdf_path = (invoice.invoice_pdf_path or "").strip()
    if not pdf_path:
        raise MembershipWelcomeStagingError("invoice_pdf_not_ready")
    if not Path(pdf_path).is_file():
        raise MembershipWelcomeStagingError("invoice_pdf_file_missing")

    try:
        message_class = classify_membership_message_class(
            session,
            member_id=member_id,
            subscription_id=subscription_id,
        )
    except MembershipMessageClassificationError as exc:
        raise MembershipWelcomeStagingError(str(exc)) from exc

    if message_class != WELCOME:
        return None

    try:
        organization_id = resolve_trusted_organization_id()
    except Exception as exc:  # noqa: BLE001 — configuration errors from invoice intent helper
        raise MembershipWelcomeStagingConfigurationError(str(exc)) from exc

    return stage_membership_welcome_outbox_event(
        session,
        organization_id=organization_id,
        member_id=member_id,
        subscription_id=subscription_id,
        invoice_id=invoice_id,
    )