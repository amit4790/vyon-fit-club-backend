"""Stage W7 membership welcome outbox events (same DB transaction as assignment)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from business_outbox.envelope import BUSINESS_SYSTEM_VYON, SCHEMA_VERSION, BusinessEventEnvelope
from models.business_outbox_event import BusinessOutboxEvent
from business_outbox.event_types import BusinessEventType
from business_outbox.membership_welcome_payload import (
    build_membership_welcome_payload,
    membership_welcome_idempotency_key,
)
from business_outbox.writer import BusinessOutboxConflictError, BusinessOutboxWriter

AGGREGATE_TYPE_SUBSCRIPTION = "membership_subscription"
ORG_TIMEZONE = "Asia/Kolkata"


def outbox_event_id_for_membership_welcome(idempotency_key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"vyon:outbox:membership-welcome:{idempotency_key.strip()}")


def _lookup_welcome_outbox_by_event_id(session: Session, event_id: UUID) -> BusinessOutboxEvent | None:
    return session.execute(
        select(BusinessOutboxEvent).where(BusinessOutboxEvent.event_id == event_id)
    ).scalar_one_or_none()


def _assert_existing_membership_welcome_replayable(
    existing: BusinessOutboxEvent,
    *,
    event_id: UUID,
    organization_id: UUID,
    subscription_id: int,
    payload: dict[str, Any],
) -> None:
    """Allow idempotent replay (e.g. duplicate capture); reject true event_id collisions."""
    if existing.event_type != BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.organization_id != organization_id:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.business_system != BUSINESS_SYSTEM_VYON:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.schema_version != SCHEMA_VERSION:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.aggregate_type != AGGREGATE_TYPE_SUBSCRIPTION:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.aggregate_id != str(subscription_id):
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.organization_timezone != ORG_TIMEZONE:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.correlation_id != event_id:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.causation_id is not None:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    if existing.payload != payload:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")


def _recover_membership_welcome_after_outbox_conflict(
    session: Session,
    event_id: UUID,
    *,
    organization_id: UUID,
    subscription_id: int,
    payload: dict[str, Any],
) -> UUID:
    """Writer strict match failed (e.g. concurrent insert, different occurred_at); replay if logical event matches."""
    existing = _lookup_welcome_outbox_by_event_id(session, event_id)
    if existing is None:
        raise BusinessOutboxConflictError("outbox_event_id_conflict")
    _assert_existing_membership_welcome_replayable(
        existing,
        event_id=event_id,
        organization_id=organization_id,
        subscription_id=subscription_id,
        payload=payload,
    )
    return existing.event_id


def stage_membership_welcome_outbox_event(
    session: Session,
    *,
    organization_id: UUID,
    member_id: int,
    subscription_id: int,
    invoice_id: int | None = None,
    occurred_at: datetime | None = None,
) -> UUID:
    idempotency_key = membership_welcome_idempotency_key(subscription_id)
    event_id = outbox_event_id_for_membership_welcome(idempotency_key)
    payload = build_membership_welcome_payload(
        subscription_id=subscription_id,
        member_id=member_id,
        idempotency_key=idempotency_key,
        invoice_id=invoice_id,
    )
    existing = _lookup_welcome_outbox_by_event_id(session, event_id)
    if existing is not None:
        _assert_existing_membership_welcome_replayable(
            existing,
            event_id=event_id,
            organization_id=organization_id,
            subscription_id=subscription_id,
            payload=payload,
        )
        return existing.event_id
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
    try:
        return BusinessOutboxWriter(session).stage(envelope)
    except BusinessOutboxConflictError:
        return _recover_membership_welcome_after_outbox_conflict(
            session,
            event_id,
            organization_id=organization_id,
            subscription_id=subscription_id,
            payload=payload,
        )