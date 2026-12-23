from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from business_outbox.envelope import BusinessEventEnvelope, validate_envelope_payload
from business_outbox.states import OUTBOX_STATE_PENDING
from models.business_outbox_event import BusinessOutboxEvent, UQ_VYON_BUSINESS_OUTBOX_EVENT_ID


class BusinessOutboxConflictError(Exception):
    """Deterministic event_id already exists with different envelope content."""


def _is_duplicate_event_id_violation(exc: IntegrityError) -> bool:
    """Postgres names the unique constraint; SQLite only reports the column."""
    message = str(getattr(exc, "orig", exc) or exc).lower()
    if UQ_VYON_BUSINESS_OUTBOX_EVENT_ID in message:
        return True
    return "business_outbox_events" in message and "event_id" in message


class BusinessOutboxWriter:
    def __init__(self, session: Session) -> None:
        self._session = session

    def stage(self, envelope: BusinessEventEnvelope) -> UUID:
        validate_envelope_payload(envelope)
        existing = self._lookup_row_by_event_id(envelope.event_id)
        if existing is not None:
            if not _envelope_matches_row(envelope, existing):
                raise BusinessOutboxConflictError("outbox_event_id_conflict")
            return existing.event_id

        row = BusinessOutboxEvent.from_envelope(envelope, state=OUTBOX_STATE_PENDING)
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError as exc:
            if not _is_duplicate_event_id_violation(exc):
                raise
            existing = self._lookup_row_by_event_id(envelope.event_id)
            if existing is None:
                raise
            if not _envelope_matches_row(envelope, existing):
                raise BusinessOutboxConflictError("outbox_event_id_conflict")
            return existing.event_id
        return row.event_id

    def _lookup_row_by_event_id(self, event_id: UUID) -> BusinessOutboxEvent | None:
        return self._session.execute(
            select(BusinessOutboxEvent).where(BusinessOutboxEvent.event_id == event_id)
        ).scalar_one_or_none()


def _uuid_equal(left: UUID | None, right: UUID | None) -> bool:
    return left == right


def _datetime_equal(left: datetime, right: datetime) -> bool:
    if left == right:
        return True

    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    return _as_utc(left) == _as_utc(right)


def _envelope_matches_row(envelope: BusinessEventEnvelope, row: BusinessOutboxEvent) -> bool:
    return (
        row.event_id == envelope.event_id
        and row.event_type == envelope.event_type.value
        and row.organization_id == envelope.organization_id
        and row.schema_version == envelope.schema_version
        and row.business_system == envelope.business_system
        and row.aggregate_type == envelope.aggregate_type
        and row.aggregate_id == envelope.aggregate_id
        and _datetime_equal(row.occurred_at, envelope.occurred_at)
        and row.organization_timezone == envelope.organization_timezone
        and _uuid_equal(row.correlation_id, envelope.correlation_id)
        and _uuid_equal(row.causation_id, envelope.causation_id)
        and row.payload == envelope.payload
    )