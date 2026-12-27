"""W3 — outbox event staged with invoice WhatsApp intent (SQLite)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import validate_invoice_whatsapp_intent_payload
from core.config import settings
from database import Base
from models import (
    BusinessOutboxEvent,
    Invoice,
    InvoiceWhatsappDeliveryIntent,
    Member,
    MembershipPlan,
    MembershipSubscription,
    User,
)
from services.invoice_whatsapp_intent_service import stage_invoice_whatsapp_delivery_intent
from services.invoice_whatsapp_outbox_service import outbox_event_id_for_idempotency_key

_ORG = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"
_TABLES = [
    User.__table__,
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    InvoiceWhatsappDeliveryIntent.__table__,
    BusinessOutboxEvent.__table__,
]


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


def _seed_invoice(db: Session) -> tuple[MembershipSubscription, Invoice]:
    plan = MembershipPlan(
        name="W3",
        family_name="F",
        duration_months=1,
        duration_label="1m",
        duration_days=30,
        base_price=100,
        tax_percent=5,
        total_price=105,
        price=105,
        is_active=True,
    )
    member = Member(full_name="W3", mobile_number="9500000001", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.flush()
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
    )
    invoice = Invoice(
        member_id=member.id,
        subscription_id=0,
        amount=105,
        status="pending",
    )
    db.add(sub)
    db.flush()
    invoice.subscription_id = sub.id
    db.add(invoice)
    db.flush()
    return sub, invoice


def test_outbox_created_with_intent_same_transaction(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    intent = stage_invoice_whatsapp_delivery_intent(
        w3_db,
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert intent is not None
    w3_db.flush()
    outbox = w3_db.execute(select(BusinessOutboxEvent)).scalar_one()
    assert outbox.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
    assert outbox.event_id == outbox_event_id_for_idempotency_key(intent.idempotency_key)
    payload = validate_invoice_whatsapp_intent_payload(outbox.payload)
    assert payload["schema_version"] == 2
    assert payload["intent_id"] == intent.id
    assert payload["subscription_id"] == sub.id
    assert payload["member_id"] == invoice.member_id
    assert payload["invoice_whatsapp_opt_in"] is True
    assert payload["utility_consent_idempotency_key"] == f"vyon:invoice:{invoice.id}:utility_opt_in"
    assert payload["consent_provenance"] == "vyon_payment_capture_checkbox"
    assert payload["phone_e164"].startswith("+")
    w3_db.rollback()
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    assert w3_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_repeat_staging_single_outbox_row(w3_db: Session) -> None:
    sub, invoice = _seed_invoice(w3_db)
    kwargs = dict(
        invoice_id=invoice.id,
        member_id=invoice.member_id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    stage_invoice_whatsapp_delivery_intent(w3_db, **kwargs)
    assert w3_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1