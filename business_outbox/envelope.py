from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from business_outbox.event_types import BusinessEventType

SCHEMA_VERSION = 1
BUSINESS_SYSTEM_VYON = "vyon"


@dataclass(frozen=True, slots=True)
class BusinessEventEnvelope:
    event_id: UUID
    event_type: BusinessEventType
    schema_version: int
    organization_id: UUID
    business_system: str
    aggregate_type: str
    aggregate_id: str
    occurred_at: datetime
    organization_timezone: str | None = None
    correlation_id: UUID | None = None
    causation_id: UUID | None = None
    payload: dict[str, Any] | None = None


def validate_envelope_payload(envelope: BusinessEventEnvelope) -> None:
    if envelope.schema_version != SCHEMA_VERSION:
        raise ValueError("unsupported_schema_version")
    if envelope.business_system != BUSINESS_SYSTEM_VYON:
        raise ValueError("invalid_business_system")
    if not envelope.aggregate_type.strip():
        raise ValueError("aggregate_type_required")
    if not envelope.aggregate_id.strip():
        raise ValueError("aggregate_id_required")