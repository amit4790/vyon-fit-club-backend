"""Payment capture transaction boundaries for intent + outbox (W3)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import app
from core.config import settings
from core.membership_lifecycle import ASSIGNMENT_INTENT_NEW
from database import Base, get_db
from business_outbox.event_types import BusinessEventType
from models import BusinessOutboxEvent, InvoiceWhatsappDeliveryIntent
from services.subscription_service import SubscriptionService
from tests.test_w2_invoice_whatsapp_payment_integration import (
    _TABLES,
    _auth_headers,
    _payment_body,
    _seed_member,
    _seed_plan,
)


@pytest.fixture()
def payment_db(monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "jwt_secret_key", "w3-hardening-jwt-secret-key-minimum-32")
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee")
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)
    monkeypatch.setattr(
        "services.invoice_service.InvoicePdfService.render_invoice_pdf",
        lambda self, payload: "/tmp/w3-hardening-invoice.pdf",
    )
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
def client(payment_db: Session) -> TestClient:
    def _override_get_db():
        try:
            yield payment_db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _assign_sub(db: Session):
    plan = _seed_plan(db)
    member = _seed_member(db, "9300000001")
    return SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )


def test_capture_whatsapp_disabled_no_intent_only_w7_outbox(client: TestClient, payment_db: Session) -> None:
    sub, _ = _assign_sub(payment_db)
    res = client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=False),
        headers=_auth_headers(),
    )
    assert res.status_code == 200
    assert payment_db.scalar(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)) == 0
    assert (
        payment_db.scalar(
            select(func.count())
            .select_from(BusinessOutboxEvent)
            .where(BusinessOutboxEvent.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value)
        )
        == 1
    )
    assert (
        payment_db.scalar(
            select(func.count())
            .select_from(BusinessOutboxEvent)
            .where(BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value)
        )
        == 0
    )


def test_capture_whatsapp_enabled_stages_intent_and_outbox(client: TestClient, payment_db: Session) -> None:
    sub, _ = _assign_sub(payment_db)
    res = client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert res.status_code == 200
    assert payment_db.scalar(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)) == 1
    assert payment_db.scalar(select(func.count()).select_from(BusinessOutboxEvent)) == 2


def test_failed_capture_after_pdf_rolls_back_before_staging(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    payment_db: Session,
) -> None:
    sub, _ = _assign_sub(payment_db)

    def boom(self, payload):  # noqa: ANN001
        raise RuntimeError("pdf_failed")

    monkeypatch.setattr("services.invoice_service.InvoicePdfService.render_invoice_pdf", boom)
    res = client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert res.status_code == 500
    assert payment_db.scalar(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)) == 0
    assert payment_db.scalar(select(func.count()).select_from(BusinessOutboxEvent)) == 0


def test_failed_capture_after_staging_rolls_back_intent_and_outbox(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    payment_db: Session,
) -> None:
    """Failure after intent/outbox staging but before commit must roll back both rows."""
    sub, _ = _assign_sub(payment_db)
    import services.invoice_service as invoice_service_module

    real_stage = invoice_service_module.stage_invoice_whatsapp_delivery_intent

    def stage_then_fail(db, **kwargs):  # noqa: ANN001
        real_stage(db, **kwargs)
        raise RuntimeError("post_stage_before_commit")

    monkeypatch.setattr(
        invoice_service_module,
        "stage_invoice_whatsapp_delivery_intent",
        stage_then_fail,
    )
    res = client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert res.status_code == 500
    assert payment_db.scalar(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)) == 0
    assert payment_db.scalar(select(func.count()).select_from(BusinessOutboxEvent)) == 0