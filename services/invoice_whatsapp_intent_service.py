"""Stage durable invoice WhatsApp delivery intents in the payment transaction (W2)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from core.phone_e164 import normalize_phone_e164
from models.invoice import Invoice
from models.invoice_whatsapp_delivery_intent import InvoiceWhatsappDeliveryIntent
from models.member import Member
from services.invoice_whatsapp_outbox_service import (
    lookup_invoice_whatsapp_intent_outbox_event,
    stage_invoice_whatsapp_intent_outbox_event,
)
from services.membership_message_classification import (
    RENEWAL,
    WELCOME,
    MembershipMessageClassificationError,
    classify_membership_message_class,
)

IST = ZoneInfo("Asia/Kolkata")
INTENT_STATE_PENDING = "pending"

UQ_INVOICE_WHATSAPP_INTENTS_INVOICE = "uq_invoice_whatsapp_intents_invoice"
UQ_INVOICE_WHATSAPP_INTENTS_IDEMPOTENCY = "uq_invoice_whatsapp_intents_idempotency"


class InvoiceWhatsappIntentConfigurationError(Exception):
    """Trusted AsyncBiz organisation UUID is missing or invalid when staging is required."""


class InvoiceWhatsappIntentError(Exception):
    """Intent staging failed; payment transaction must roll back."""


def invoice_whatsapp_idempotency_key(invoice_id: int) -> str:
    return f"vyon:invoice:{invoice_id}"


def dispatch_date_ist_for_now(now: datetime | None = None) -> date:
    current = now or datetime.now(timezone.utc)
    return current.astimezone(IST).date()


def _integrity_error_is_recoverable_intent_duplicate(exc: IntegrityError) -> bool:
    """True only for the two intent unique constraints (invoice_id or idempotency_key)."""
    message = str(getattr(exc, "orig", exc) or exc).lower()
    return UQ_INVOICE_WHATSAPP_INTENTS_INVOICE in message or UQ_INVOICE_WHATSAPP_INTENTS_IDEMPOTENCY in message


def _existing_intent_for_invoice(session: Session, invoice_id: int) -> InvoiceWhatsappDeliveryIntent | None:
    return session.execute(
        select(InvoiceWhatsappDeliveryIntent).where(InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id)
    ).scalar_one_or_none()


def _existing_intent_for_idempotency_key(
    session: Session,
    idempotency_key: str,
) -> InvoiceWhatsappDeliveryIntent | None:
    return session.execute(
        select(InvoiceWhatsappDeliveryIntent).where(
            InvoiceWhatsappDeliveryIntent.idempotency_key == idempotency_key
        )
    ).scalar_one_or_none()


def _recover_intent_after_duplicate(
    session: Session,
    *,
    invoice_id: int,
    idempotency_key: str,
) -> InvoiceWhatsappDeliveryIntent:
    by_invoice = _existing_intent_for_invoice(session, invoice_id)
    by_key = _existing_intent_for_idempotency_key(session, idempotency_key)

    if by_invoice is not None and by_key is not None:
        if by_invoice.id != by_key.id:
            raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")
        candidate = by_invoice
    elif by_invoice is not None:
        candidate = by_invoice
    elif by_key is not None:
        candidate = by_key
    else:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_persist_failed")

    if candidate.invoice_id != invoice_id or candidate.idempotency_key != idempotency_key:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")
    return candidate


def _load_invoice_or_error(session: Session, invoice_id: int) -> Invoice:
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        raise InvoiceWhatsappIntentError("invoice_not_found_for_intent")
    return invoice


def _validate_payment_context(
    session: Session,
    *,
    invoice_id: int,
    member_id: int,
    organization_id: UUID,
    subscription_id: int,
    intent: InvoiceWhatsappDeliveryIntent,
) -> int:
    if intent.invoice_id != invoice_id or intent.idempotency_key != invoice_whatsapp_idempotency_key(invoice_id):
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")
    if intent.member_id != member_id or intent.organization_id != organization_id:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")
    invoice = _load_invoice_or_error(session, invoice_id)
    if invoice.member_id != member_id:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")
    if invoice.subscription_id != subscription_id:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_subscription_mismatch")
    return invoice.subscription_id


def _member_phone_e164_for_staging(session: Session, member_id: int) -> str:
    """GMS trusted-source parity: mobile_number when populated, else phone; shared normalizer."""
    member = session.get(Member, member_id)
    if member is None:
        raise InvoiceWhatsappIntentError("member_not_found_for_intent")
    mobile = (member.mobile_number or "").strip()
    phone = (member.phone or "").strip()
    raw = mobile if mobile else phone
    if not raw:
        raise InvoiceWhatsappIntentError("member_phone_invalid_for_intent")
    normalized = normalize_phone_e164(raw)
    if not normalized.ok or normalized.value is None:
        raise InvoiceWhatsappIntentError("member_phone_invalid_for_intent")
    return normalized.value


def _finalize_staged_intent(
    session: Session,
    intent: InvoiceWhatsappDeliveryIntent,
    *,
    subscription_id: int,
    now: datetime | None,
    allow_initial_outbox: bool,
) -> InvoiceWhatsappDeliveryIntent:
    session.refresh(intent, attribute_names=["created_at"])
    authoritative_subscription_id = subscription_id
    existing_outbox = lookup_invoice_whatsapp_intent_outbox_event(session, intent.idempotency_key)
    if existing_outbox is not None and existing_outbox.payload is not None:
        stage_invoice_whatsapp_intent_outbox_event(
            session,
            intent=intent,
            subscription_id=authoritative_subscription_id,
            replay_payload=dict(existing_outbox.payload),
            now=now,
        )
        return intent
    if not allow_initial_outbox:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_outbox_missing_for_intent")
    phone_e164 = _member_phone_e164_for_staging(session, intent.member_id)
    stage_invoice_whatsapp_intent_outbox_event(
        session,
        intent=intent,
        subscription_id=authoritative_subscription_id,
        phone_e164=phone_e164,
        now=now,
    )
    return intent


def resolve_trusted_organization_id() -> UUID:
    raw = (settings.gms_vyon_organization_id or "").strip()
    if not raw:
        raise InvoiceWhatsappIntentConfigurationError(
            "GMS_VYON_ORGANIZATION_ID is required for invoice WhatsApp intent staging"
        )
    try:
        return UUID(raw)
    except ValueError as exc:
        raise InvoiceWhatsappIntentConfigurationError(
            "GMS_VYON_ORGANIZATION_ID must be a valid UUID"
        ) from exc


def _should_stage_intent_for_class(
    membership_message_class: str,
    *,
    send_invoice_on_whatsapp: bool,
) -> bool:
    """Checkbox opt-in applies equally to welcome and renewal; class only selects message type."""
    if membership_message_class not in (WELCOME, RENEWAL):
        return False
    return bool(send_invoice_on_whatsapp)


def stage_invoice_whatsapp_delivery_intent(
    session: Session,
    *,
    invoice_id: int,
    member_id: int,
    subscription_id: int,
    send_invoice_on_whatsapp: bool,
    now: datetime | None = None,
) -> InvoiceWhatsappDeliveryIntent | None:
    invoice = _load_invoice_or_error(session, invoice_id)
    if invoice.member_id != member_id or invoice.subscription_id != subscription_id:
        raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_association_mismatch")

    try:
        membership_message_class = classify_membership_message_class(
            session,
            member_id=member_id,
            subscription_id=subscription_id,
        )
    except MembershipMessageClassificationError as exc:
        raise InvoiceWhatsappIntentError(str(exc)) from exc

    if not _should_stage_intent_for_class(
        membership_message_class,
        send_invoice_on_whatsapp=send_invoice_on_whatsapp,
    ):
        return None

    organization_id = resolve_trusted_organization_id()
    idempotency_key = invoice_whatsapp_idempotency_key(invoice_id)

    with session.no_autoflush:
        existing = _existing_intent_for_invoice(session, invoice_id)
        if existing is not None:
            subscription_id = _validate_payment_context(
                session,
                invoice_id=invoice_id,
                member_id=member_id,
                organization_id=organization_id,
                subscription_id=subscription_id,
                intent=existing,
            )
            return _finalize_staged_intent(
                session,
                existing,
                subscription_id=subscription_id,
                now=now,
                allow_initial_outbox=False,
            )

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
            if not _integrity_error_is_recoverable_intent_duplicate(exc):
                raise InvoiceWhatsappIntentError("invoice_whatsapp_intent_persist_failed") from exc
            recovered = _recover_intent_after_duplicate(
                session,
                invoice_id=invoice_id,
                idempotency_key=idempotency_key,
            )
            subscription_id = _validate_payment_context(
                session,
                invoice_id=invoice_id,
                member_id=member_id,
                organization_id=organization_id,
                subscription_id=subscription_id,
                intent=recovered,
            )
            return _finalize_staged_intent(
                session,
                recovered,
                subscription_id=subscription_id,
                now=now,
                allow_initial_outbox=False,
            )
        return _finalize_staged_intent(
            session,
            row,
            subscription_id=subscription_id,
            now=now,
            allow_initial_outbox=True,
        )