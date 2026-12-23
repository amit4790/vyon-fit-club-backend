"""Stage durable invoice WhatsApp delivery intents in the payment transaction (W2)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from models.invoice_whatsapp_delivery_intent import InvoiceWhatsappDeliveryIntent
from services.membership_message_classification import (
    MembershipMessageClassificationError,
    classify_membership_message_class,
)

IST = ZoneInfo("Asia/Kolkata")
INTENT_STATE_PENDING = "pending"


class InvoiceWhatsappIntentConfigurationError(Exception):
    """Trusted AsyncBiz organisation UUID is missing or invalid when staging was requested."""


class InvoiceWhatsappIntentError(Exception):
    """Intent staging failed; payment transaction must roll back."""


def invoice_whatsapp_idempotency_key(invoice_id: int) -> str:
    return f"vyon:invoice:{invoice_id}"


def dispatch_date_ist_for_now(now: datetime | None = None) -> date:
    current = now or datetime.now(timezone.utc)
    return current.astimezone(IST).date()


def _integrity_error_is_duplicate_invoice(exc: IntegrityError) -> bool:
    """True only when the invoice_id unique constraint fired (safe idempotent recovery)."""
    orig = getattr(exc, "orig", None)
    message = str(orig or exc).lower()
    return "uq_invoice_whatsapp_intents_invoice" in message or (
        "invoice_whatsapp_delivery_intents" in message and "invoice_id" in message and "unique" in message
    )


def _existing_intent_for_invoice(session: Session, invoice_id: int) -> InvoiceWhatsappDeliveryIntent | None:
    return session.execute(
        select(InvoiceWhatsappDeliveryIntent).where(InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id)
    ).scalar_one_or_none()


def resolve_trusted_organization_id() -> UUID:
    raw = (settings.gms_vyon_organization_id or "").strip()
    if not raw:
        raise InvoiceWhatsappIntentConfigurationError(
            "GMS_VYON_ORGANIZATION_ID is required when send_invoice_on_whatsapp is enabled"
        )
    try:
        return UUID(raw)
    except ValueError as exc:
        raise InvoiceWhatsappIntentConfigurationError(
            "GMS_VYON_ORGANIZATION_ID must be a valid UUID"
        ) from exc


def stage_invoice_whatsapp_delivery_intent(
    session: Session,
    *,
    invoice_id: int,
    member_id: int,
    subscription_id: int,
    send_invoice_on_whatsapp: bool,
    now: datetime | None = None,
) -> InvoiceWhatsappDeliveryIntent | None:
    if not send_invoice_on_whatsapp:
        return None

    organization_id = resolve_trusted_organization_id()
    idempotency_key = invoice_whatsapp_idempotency_key(invoice_id)

    with session.no_autoflush:
        existing = _existing_intent_for_invoice(session, invoice_id)
        if existing is not None:
            return existing

        try:
            membership_message_class = classify_membership_message_class(
                session,
                member_id=member_id,
                subscription_id=subscription_id,
            )
        except MembershipMessageClassificationError as exc:
            raise InvoiceWhatsappIntentError(str(exc)) from exc

        row = InvoiceWhatsappDeliveryIntent(
            organization_id=organization_id,
            invoice_id=invoice_id,
            member_id=member_id,
            idempotency_key=idempotency_key,
            state=INTENT_STATE_PENDING,
            dispatch_date_ist=dispatch_date_ist_for_now(now),
            membership_message_class=membership_message_class,
        )
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError as exc:
            if not _integrity_error_is_duplicate_invoice(exc):
                raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_persist_failed") from exc
            dup = _existing_intent_for_invoice(session, invoice_id)
            if dup is not None:
                return dup
            raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_persist_failed") from exc
        return row