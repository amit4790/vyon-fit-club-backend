from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from business_outbox.envelope import BusinessEventEnvelope, validate_envelope_payload
from business_outbox.states import OUTBOX_STATE_PENDING
from models.business_outbox_event import BusinessOutboxEvent, UQ_VYON_BUSINESS_OUTBOX_EVENT_ID


class BusinessOutboxWriter:
    def __init__(self, session: Session) -> None:
        self._session = session

    def stage(self, envelope: BusinessEventEnvelope) -> UUID:
        validate_envelope_payload(envelope)
        row = BusinessOutboxEvent.from_envelope(envelope, state=OUTBOX_STATE_PENDING)
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError as exc:
            message = str(getattr(exc, "orig", exc) or exc).lower()
            if UQ_VYON_BUSINESS_OUTBOX_EVENT_ID not in message:
                raise
            existing = self._session.execute(
                select(BusinessOutboxEvent).where(BusinessOutboxEvent.event_id == envelope.event_id)
            ).scalar_one_or_none()
            if existing is None:
                raise
            return existing.event_id
        return row.event_id