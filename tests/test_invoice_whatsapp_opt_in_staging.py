"""Invoice WhatsApp opt-in v2 staging boundaries (GMS consent contract; not executed in CI agent)."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import (
    PAYLOAD_SCHEMA_VERSION_V2,
    utility_consent_idempotency_key_for_invoice,
    validate_invoice_whatsapp_intent_payload,
)
from core.config import settings
from database import Base
from models import BusinessOutboxEvent, InvoiceWhatsappDeliveryIntent
from services.invoice_whatsapp_intent_service import (
    InvoiceWhatsappIntentError,
    stage_invoice_whatsapp_delivery_intent,
)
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


def test_no_checkbox_no_intent_or_outbox(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    result = stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=False,
    )
    assert result is None
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


def test_explicit_opt_in_stages_v2_trusted_evidence(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent = stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert intent is not None
    row = w3_db.execute(
        select(BusinessOutboxEvent).where(
            BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
        )
    ).scalar_one()
    payload = validate_invoice_whatsapp_intent_payload(row.payload)
    assert payload["schema_version"] == PAYLOAD_SCHEMA_VERSION_V2
    assert payload["invoice_id"] == invoice.id
    assert payload["member_id"] == invoice.member_id
    assert payload["subscription_id"] == sub.id
    assert payload["invoice_whatsapp_opt_in"] is True
    assert payload["utility_consent_idempotency_key"] == utility_consent_idempotency_key_for_invoice(
        invoice.id
    )
    assert payload["consent_provenance"] == "vyon_payment_capture_checkbox"


def test_malformed_member_phone_fails_closed(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    from models import Member

    member = w3_db.get(Member, invoice.member_id)
    assert member is not None
    member.mobile_number = "12"
    w3_db.flush()
    with pytest.raises(InvoiceWhatsappIntentError, match="member_phone"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_invoice_identity_mismatch_rejected(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id + 999,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_duplicate_staging_one_intent_one_outbox(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    kwargs = dict(
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    first = stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    second = stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    assert first is not None and second is not None
    assert first.id == second.id
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_historical_replay_without_checkbox_does_not_fabricate_consent(w3_db: Session) -> None:
    """Existing paid invoice with no prior intent: omitted/false checkbox must not stage opt-in evidence."""
    sub, invoice = _seed_invoice(w3_db)
    invoice.status = "paid"
    w3_db.commit()
    assert (
        stage_invoice_whatsapp_delivery_intent(
            w3_db,
            invoice_id=invoice.id,
            member_id=invoice.member_id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=False,
        )
        is None
    )
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0