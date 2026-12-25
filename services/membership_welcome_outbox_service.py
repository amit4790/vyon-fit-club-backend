"""Stage W7 membership welcome outbox events (same DB transaction as assignment)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy.orm import Session

from business_outbox.envelope import BUSINESS_SYSTEM_VYON, SCHEMA_VERSION, BusinessEventEnvelope
from business_outbox.event_types import BusinessEventType
from business_outbox.membership_welcome_payload import (
    build_membership_welcome_payload,
    membership_welcome_idempotency_key,
)
from business_outbox.writer import BusinessOutboxWriter

AGGREGATE_TYPE_SUBSCRIPTION = "membership_subscription"
ORG_TIMEZONE = "Asia/Kolkata"


def outbox_event_id_for_membership_welcome(idempotency_key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"vyon:outbox:membership-welcome:{idempotency_key.strip()}")


def stage_membership_welcome_outbox_event(
    session: Session,
    *,
    organization_id: UUID,
    member_id: int,
    subscription_id: int,
    occurred_at: datetime | None = None,
) -> UUID:
    idempotency_key = membership_welcome_idempotency_key(subscription_id)
    payload = build_membership_welcome_payload(
        subscription_id=subscription_id,
        member_id=member_id,
        idempotency_key=idempotency_key,
    )
    event_id = outbox_event_id_for_membership_welcome(idempotency_key)
    when = occurred_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    envelope = BusinessEventEnvelope(
        event_id=event_id,
        event_type=BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED,
        schema_version=SCHEMA_VERSION,
        organization_id=organization_id,
        business_system=BUSINESS_SYSTEM_VYON,
        aggregate_type=AGGREGATE_TYPE_SUBSCRIPTION,
        aggregate_id=str(subscription_id),
        occurred_at=when,
        organization_timezone=ORG_TIMEZONE,
        correlation_id=event_id,
        payload=payload,
    )
    return BusinessOutboxWriter(session).stage(envelope)