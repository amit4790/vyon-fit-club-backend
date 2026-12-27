"""Stage W3 outbox events for invoice WhatsApp intents (same DB transaction as W2)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.orm import Session

from business_outbox.envelope import SCHEMA_VERSION, BUSINESS_SYSTEM_VYON, BusinessEventEnvelope
from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import build_invoice_whatsapp_intent_payload
from business_outbox.writer import BusinessOutboxWriter
from models.invoice_whatsapp_delivery_intent import InvoiceWhatsappDeliveryIntent

AGGREGATE_TYPE_INTENT = "invoice_whatsapp_delivery_intent"
ORG_TIMEZONE = "Asia/Kolkata"


def outbox_event_id_for_idempotency_key(idempotency_key: str) -> UUID:
    """Deterministic event UUID for at-least-once delivery without duplicate business effects."""
    return uuid5(NAMESPACE_URL, f"vyon:outbox:invoice-whatsapp:{idempotency_key.strip()}")


def _occurred_at_for_intent_outbox(
    intent: InvoiceWhatsappDeliveryIntent,
    *,
    now: datetime | None,
) -> datetime:
    """Stable timestamp so idempotent re-staging replays the same envelope."""
    if intent.created_at is not None:
        occurred = intent.created_at
        if occurred.tzinfo is None:
            return occurred.replace(tzinfo=timezone.utc)
        return occurred
    return now or datetime.now(timezone.utc)


def stage_invoice_whatsapp_intent_outbox_event(
    session: Session,
    *,
    intent: InvoiceWhatsappDeliveryIntent,
    subscription_id: int,
    phone_e164: str,
    now: datetime | None = None,
) -> UUID:
    if intent.created_at is None:
        session.refresh(intent, attribute_names=["created_at"])
    occurred = _occurred_at_for_intent_outbox(intent, now=now)
    idempotency_key = intent.idempotency_key
    payload = build_invoice_whatsapp_intent_payload(
        intent_id=intent.id,
        invoice_id=intent.invoice_id,
        subscription_id=subscription_id,
        member_id=intent.member_id,
        phone_e164=phone_e164,
        idempotency_key=idempotency_key,
        membership_message_class=intent.membership_message_class,
        invoice_whatsapp_opt_in=True,
    )
    envelope = BusinessEventEnvelope(
        event_id=outbox_event_id_for_idempotency_key(idempotency_key),
        event_type=BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED,
        schema_version=SCHEMA_VERSION,
        organization_id=intent.organization_id,
        business_system=BUSINESS_SYSTEM_VYON,
        aggregate_type=AGGREGATE_TYPE_INTENT,
        aggregate_id=str(intent.id),
        occurred_at=occurred,
        organization_timezone=ORG_TIMEZONE,
        correlation_id=outbox_event_id_for_idempotency_key(idempotency_key),
        payload=payload,
    )
    return BusinessOutboxWriter(session).stage(envelope)