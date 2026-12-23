"""W3 hardening — Vyon intent/outbox idempotency, conflicts, and payload parity."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from database import Base

from business_outbox.envelope import BusinessEventEnvelope, SCHEMA_VERSION
from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import (
    InvoiceWhatsappIntentPayloadError,
    validate_invoice_whatsapp_intent_payload,
)
from business_outbox.writer import BusinessOutboxConflictError, BusinessOutboxWriter
from models.business_outbox_event import BusinessOutboxEvent
from models.invoice_whatsapp_delivery_intent import InvoiceWhatsappDeliveryIntent
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from services.invoice_whatsapp_intent_service import (
    InvoiceWhatsappIntentError,
    invoice_whatsapp_idempotency_key,
    stage_invoice_whatsapp_delivery_intent,
)
from services.invoice_whatsapp_outbox_service import outbox_event_id_for_idempotency_key
from tests.test_w3_vyon_outbox_staging import _ORG, _TABLES, _seed_invoice


@pytest.fixture()
def w3_db(monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine, tables=_TABLES)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def w3_invoice_bundle(w3_db: Session) -> tuple[int, int, int]:
    sub, invoice = _seed_invoice(w3_db)
    return invoice.id, invoice.member_id, sub.id


def _base_envelope(org_id: UUID, event_id: UUID, **overrides) -> BusinessEventEnvelope:
    defaults = {
        "event_id": event_id,
        "event_type": BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED,
        "schema_version": SCHEMA_VERSION,
        "organization_id": org_id,
        "business_system": "vyon",
        "aggregate_type": "invoice_whatsapp_delivery_intent",
        "aggregate_id": "1",
        "occurred_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        "organization_timezone": "Asia/Kolkata",
        "correlation_id": event_id,
        "causation_id": None,
        "payload": {
            "schema_version": 1,
            "intent_id": 1,
            "invoice_id": 42,
            "subscription_id": 1,
            "idempotency_key": "vyon:invoice:42",
        },
    }
    defaults.update(overrides)
    return BusinessEventEnvelope(**defaults)


@pytest.mark.parametrize(
    "override_field,override_value",
    [
        ("correlation_id", uuid4()),
        ("organization_timezone", "UTC"),
        ("occurred_at", datetime(2025, 1, 1, tzinfo=timezone.utc)),
        ("aggregate_id", "99"),
        ("organization_id", uuid4()),
    ],
)
def test_outbox_conflict_on_envelope_field_mismatch(
    w3_db: Session, override_field: str, override_value
) -> None:
    org_id = UUID(_ORG)
    event_id = outbox_event_id_for_idempotency_key("vyon:invoice:42")
    writer = BusinessOutboxWriter(w3_db)
    writer.stage(_base_envelope(org_id, event_id))
    w3_db.flush()
    if override_field == "organization_id":
        conflicting = _base_envelope(override_value, event_id)
    else:
        conflicting = _base_envelope(org_id, event_id, **{override_field: override_value})
    with pytest.raises(BusinessOutboxConflictError):
        writer.stage(conflicting)


def test_outbox_payload_conflict(w3_db: Session) -> None:
    org_id = UUID(_ORG)
    event_id = outbox_event_id_for_idempotency_key("vyon:invoice:42")
    writer = BusinessOutboxWriter(w3_db)
    writer.stage(_base_envelope(org_id, event_id))
    w3_db.flush()
    bad_payload = {
        "schema_version": 1,
        "intent_id": 1,
        "invoice_id": 42,
        "subscription_id": 99,
        "idempotency_key": "vyon:invoice:42",
    }
    with pytest.raises(BusinessOutboxConflictError):
        writer.stage(_base_envelope(org_id, event_id, payload=bad_payload))


def test_subscription_mismatch_rejected(w3_db: Session, w3_invoice_bundle) -> None:
    invoice_id, member_id, subscription_id = w3_invoice_bundle
    org_id = UUID(_ORG)
    intent = InvoiceWhatsappDeliveryIntent(
        organization_id=org_id,
        invoice_id=invoice_id,
        member_id=member_id,
        idempotency_key=invoice_whatsapp_idempotency_key(invoice_id),
        state="pending",
        dispatch_date_ist=datetime.now(timezone.utc).date(),
    )
    w3_db.add(intent)
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice_id,
            member_id=member_id,
            subscription_id=subscription_id + 999,
            send_invoice_on_whatsapp=True,
        )


@pytest.mark.parametrize(
    "payload,error_match",
    [
        ({"schema_version": 1, "intent_id": 0, "invoice_id": 1, "subscription_id": 1, "idempotency_key": "vyon:invoice:1"}, "intent_id"),
        ({"schema_version": 1, "intent_id": 1, "invoice_id": -1, "subscription_id": 1, "idempotency_key": "vyon:invoice:-1"}, "invoice_id"),
        ({"schema_version": 9, "intent_id": 1, "invoice_id": 1, "subscription_id": 1, "idempotency_key": "vyon:invoice:1"}, "unsupported"),
        ({"schema_version": 1, "intent_id": 1, "invoice_id": 1, "subscription_id": 1, "idempotency_key": "bad"}, "idempotency"),
        ({"schema_version": 1, "intent_id": 1, "invoice_id": 1, "subscription_id": 1, "idempotency_key": "vyon:invoice:1", "membership_message_class": "promo"}, "membership"),
        (None, "payload_required"),
    ],
)
def test_payload_validation_boundaries(payload, error_match: str) -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match=error_match):
        validate_invoice_whatsapp_intent_payload(payload)