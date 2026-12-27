"""Stage W3 outbox events for invoice WhatsApp intents (same DB transaction as W2)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from business_outbox.envelope import SCHEMA_VERSION, BUSINESS_SYSTEM_VYON, BusinessEventEnvelope
from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import (
    PAYLOAD_SCHEMA_VERSION_V2,
    build_invoice_whatsapp_intent_payload,
    validate_invoice_whatsapp_intent_payload,
)
from business_outbox.writer import BusinessOutboxWriter
from models.business_outbox_event import BusinessOutboxEvent
from models.invoice_whatsapp_delivery_intent import InvoiceWhatsappDeliveryIntent

AGGREGATE_TYPE_INTENT = "invoice_whatsapp_delivery_intent"
ORG_TIMEZONE = "Asia/Kolkata"


class InvoiceWhatsappOutboxStagingError(ValueError):
    """Outbox staging payload does not match the durable intent."""


def outbox_event_id_for_idempotency_key(idempotency_key: str) -> UUID:
    """Deterministic event UUID for at-least-once delivery without duplicate business effects."""
    return uuid5(NAMESPACE_URL, f"vyon:outbox:invoice-whatsapp:{idempotency_key.strip()}")


def lookup_invoice_whatsapp_intent_outbox_event(
    session: Session,
    intent: InvoiceWhatsappDeliveryIntent,
) -> BusinessOutboxEvent | None:
    """Locate a durable outbox row for replay, including corrupted envelope metadata."""
    event_id = outbox_event_id_for_idempotency_key(intent.idempotency_key)
    by_event_id = session.execute(
        select(BusinessOutboxEvent).where(BusinessOutboxEvent.event_id == event_id)
    ).scalar_one_or_none()
    if by_event_id is not None:
        return by_event_id

    matches = session.scalars(
        select(BusinessOutboxEvent).where(
            BusinessOutboxEvent.organization_id == intent.organization_id,
            BusinessOutboxEvent.aggregate_type == AGGREGATE_TYPE_INTENT,
            BusinessOutboxEvent.aggregate_id == str(intent.id),
        )
    ).all()
    if not matches:
        return None
    if len(matches) > 1:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_identity_lookup_ambiguous")
    return matches[0]


def _assert_replay_payload_matches_intent(
    payload: dict[str, Any],
    *,
    intent: InvoiceWhatsappDeliveryIntent,
    subscription_id: int,
) -> dict[str, Any]:
    """Validate identity only; replay must use the persisted payload verbatim (writer equality)."""
    persisted = dict(payload)
    validated = validate_invoice_whatsapp_intent_payload(persisted)
    if validated["intent_id"] != intent.id:
        raise InvoiceWhatsappOutboxStagingError("replay_payload_intent_mismatch")
    if validated["invoice_id"] != intent.invoice_id:
        raise InvoiceWhatsappOutboxStagingError("replay_payload_invoice_mismatch")
    if validated["subscription_id"] != subscription_id:
        raise InvoiceWhatsappOutboxStagingError("replay_payload_subscription_mismatch")
    if validated["idempotency_key"] != intent.idempotency_key:
        raise InvoiceWhatsappOutboxStagingError("replay_payload_idempotency_mismatch")
    if validated["schema_version"] == PAYLOAD_SCHEMA_VERSION_V2:
        if validated["member_id"] != intent.member_id:
            raise InvoiceWhatsappOutboxStagingError("replay_payload_member_mismatch")
    return dict(payload)


def _validate_existing_outbox_row_identity_for_replay(
    row: BusinessOutboxEvent,
    *,
    intent: InvoiceWhatsappDeliveryIntent,
    idempotency_key: str,
    replay_payload: dict[str, Any],
) -> datetime:
    """Ensure the durable outbox row matches trusted envelope identity before reusing occurred_at."""
    expected_event_id = outbox_event_id_for_idempotency_key(idempotency_key)
    if row.event_id != expected_event_id:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_event_id_mismatch")
    if row.event_type != BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_event_type_mismatch")
    if row.organization_id != intent.organization_id:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_organization_mismatch")
    if row.business_system != BUSINESS_SYSTEM_VYON:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_business_system_mismatch")
    if row.aggregate_type != AGGREGATE_TYPE_INTENT:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_aggregate_type_mismatch")
    if row.aggregate_id != str(intent.id):
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_aggregate_id_mismatch")
    if row.schema_version != SCHEMA_VERSION:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_schema_version_mismatch")
    expected_correlation_id = outbox_event_id_for_idempotency_key(idempotency_key)
    if row.correlation_id != expected_correlation_id:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_correlation_mismatch")
    if row.organization_timezone != ORG_TIMEZONE:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_timezone_mismatch")
    if row.occurred_at is None:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_occurred_at_missing")
    if row.payload is None or dict(row.payload) != replay_payload:
        raise InvoiceWhatsappOutboxStagingError("replay_outbox_payload_mismatch")
    return row.occurred_at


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
    phone_e164: str | None = None,
    replay_payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> UUID:
    idempotency_key = intent.idempotency_key
    existing_row = lookup_invoice_whatsapp_intent_outbox_event(session, intent)

    if replay_payload is not None:
        if existing_row is None:
            raise InvoiceWhatsappOutboxStagingError("replay_outbox_row_missing")
        payload = _assert_replay_payload_matches_intent(
            replay_payload,
            intent=intent,
            subscription_id=subscription_id,
        )
        occurred = _validate_existing_outbox_row_identity_for_replay(
            existing_row,
            intent=intent,
            idempotency_key=idempotency_key,
            replay_payload=payload,
        )
        organization_timezone = ORG_TIMEZONE
        correlation_id = outbox_event_id_for_idempotency_key(idempotency_key)
        aggregate_id = str(intent.id)
    else:
        if intent.created_at is None:
            session.refresh(intent, attribute_names=["created_at"])
        occurred = _occurred_at_for_intent_outbox(intent, now=now)
        organization_timezone = ORG_TIMEZONE
        correlation_id = outbox_event_id_for_idempotency_key(idempotency_key)
        aggregate_id = str(intent.id)
        if not phone_e164:
            raise InvoiceWhatsappOutboxStagingError("phone_e164_required_for_initial_staging")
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
        aggregate_id=aggregate_id,
        occurred_at=occurred,
        organization_timezone=organization_timezone,
        correlation_id=correlation_id,
        payload=payload,
    )
    return BusinessOutboxWriter(session).stage(envelope)