"""W2 HTTP integration: admin payment capture → invoice WhatsApp intent (SQLite TestClient)."""

from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import app
from core.config import settings
from core.membership_lifecycle import ASSIGNMENT_INTENT_NEW, ASSIGNMENT_INTENT_RENEW
from core.roles import UserRole
from database import Base, get_db
from models import (
    BusinessOutboxEvent,
    Invoice,
    InvoiceWhatsappDeliveryIntent,
    Member,
    MembershipPlan,
    MembershipSubscription,
)
from schemas.auth import UserInfo
from business_outbox.event_types import BusinessEventType
from business_outbox.invoice_whatsapp_intent_payload import validate_invoice_whatsapp_intent_payload
from services.auth_service import AuthService
from services.subscription_service import SubscriptionService
from tests.invoice_pdf_test_stub import patch_render_invoice_pdf_to_tmp


def _outbox_event_count(db: Session, event_type: BusinessEventType) -> int:
    return db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == event_type.value)
    ).scalar_one()

_ORG_UUID = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"

_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    InvoiceWhatsappDeliveryIntent.__table__,
    BusinessOutboxEvent.__table__,
]


@pytest.fixture(autouse=True)
def _jwt_and_side_effects(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "jwt_secret_key", "w2-integration-jwt-secret-key-min-32-chars")
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG_UUID)
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)
    patch_render_invoice_pdf_to_tmp(monkeypatch, tmp_path)


@pytest.fixture()
def payment_db() -> Session:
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
def admin_client(payment_db: Session) -> TestClient:
    def _override_get_db():
        try:
            yield payment_db
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _auth_headers() -> dict[str, str]:
    token = AuthService.create_access_token(
        UserInfo(
            id="1",
            name="Admin",
            email="admin@integration.test",
            role=UserRole.SUPER_ADMIN.value,
        )
    )
    return {"Authorization": f"Bearer {token}"}


def _seed_plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Integration Monthly",
        family_name="VYON",
        duration_months=1,
        duration_label="1 Month",
        duration_days=30,
        base_price=1000,
        tax_percent=5,
        total_price=1050,
        price=1050,
        is_active=True,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def _seed_member(db: Session, mobile: str) -> Member:
    member = Member(
        full_name="Integration Member",
        mobile_number=mobile,
        joined_at=date.today(),
        status="active",
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def _payment_body(*, send_invoice_on_whatsapp: bool) -> dict:
    return {
        "final_amount_received": 1050.0,
        "amount_paid_today": 1050.0,
        "payment_mode": "cash",
        "send_invoice_on_whatsapp": send_invoice_on_whatsapp,
    }


def test_http_capture_without_flag_leaves_no_intent(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000001")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=False),
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "paid"
    assert payment_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(payment_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0
    assert _outbox_event_count(payment_db, BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED) == 1


def test_http_capture_omits_whatsapp_field_leaves_no_intent(admin_client: TestClient, payment_db: Session) -> None:
    """JSON body without send_invoice_on_whatsapp — schema default false, no invoice intent."""
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000099")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json={
            "final_amount_received": 1050.0,
            "amount_paid_today": 1050.0,
            "payment_mode": "cash",
        },
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["status"] == "paid"
    assert payment_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(payment_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0


def test_http_capture_with_flag_stages_intent(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000002")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    intent = payment_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    invoice = payment_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert intent.invoice_id == invoice.id
    assert intent.organization_id == UUID(_ORG_UUID)
    assert intent.membership_message_class == "welcome"
    assert intent.state == "pending"
    assert invoice.status == "paid"
    assert _outbox_event_count(payment_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 1
    assert _outbox_event_count(payment_db, BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED) == 1
    invoice_outbox = payment_db.execute(
        select(BusinessOutboxEvent).where(
            BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
        )
    ).scalar_one()
    staged_payload = validate_invoice_whatsapp_intent_payload(invoice_outbox.payload)
    assert staged_payload["schema_version"] == 2
    assert staged_payload["invoice_whatsapp_opt_in"] is True
    assert staged_payload["utility_consent_idempotency_key"] == f"vyon:invoice:{invoice.id}:utility_opt_in"
    assert staged_payload["consent_provenance"] == "vyon_payment_capture_checkbox"


def test_http_duplicate_capture_preserves_v2_payload_when_phone_changes(
    admin_client: TestClient,
    payment_db: Session,
) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9876543210")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    body = _payment_body(send_invoice_on_whatsapp=True)
    assert admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=body,
        headers=_auth_headers(),
    ).status_code == 200
    first_row = payment_db.execute(
        select(BusinessOutboxEvent).where(
            BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
        )
    ).scalar_one()
    first_payload = dict(first_row.payload)
    assert validate_invoice_whatsapp_intent_payload(first_payload)["phone_e164"] == "+919876543210"
    member = payment_db.get(Member, member.id)
    assert member is not None
    member.mobile_number = "9123456789"
    payment_db.commit()
    assert admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=body,
        headers=_auth_headers(),
    ).status_code == 200
    assert _outbox_event_count(payment_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 1
    second_payload = dict(
        payment_db.execute(
            select(BusinessOutboxEvent).where(
                BusinessOutboxEvent.event_type == BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED.value
            )
        ).scalar_one().payload
    )
    assert second_payload == first_payload
    assert validate_invoice_whatsapp_intent_payload(second_payload)["phone_e164"] == "+919876543210"


def test_http_capture_missing_org_config_returns_503_and_rolls_back_invoice(
    monkeypatch: pytest.MonkeyPatch,
    admin_client: TestClient,
    payment_db: Session,
) -> None:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "")
    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        lambda *args, **kwargs: None,
    )
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000003")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    invoice = payment_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    before_status = invoice.status

    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert response.status_code == 503
    assert "GMS_VYON_ORGANIZATION_ID" in response.json()["detail"]
    payment_db.expire_all()
    invoice = payment_db.get(Invoice, invoice.id)
    assert invoice is not None
    assert invoice.status == before_status
    assert payment_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_http_capture_renewal_classifies_intent(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000004")
    first, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    first.status = "expired"
    payment_db.commit()

    second, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{second.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    intent = payment_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert intent.membership_message_class == "renewal"


def test_http_capture_malformed_org_returns_503(
    monkeypatch: pytest.MonkeyPatch,
    admin_client: TestClient,
    payment_db: Session,
) -> None:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "not-a-valid-uuid")
    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        lambda *args, **kwargs: None,
    )
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000006")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert response.status_code == 503
    assert "valid UUID" in response.json()["detail"]


def test_http_validation_error_unchanged_when_whatsapp_flag_false(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000007")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json={
            "final_amount_received": 1050.0,
            "amount_paid_today": 1050.0,
            "payment_mode": "not_a_valid_mode",
            "send_invoice_on_whatsapp": False,
        },
        headers=_auth_headers(),
    )
    # App maps RequestValidationError → 400 (invalid body; WhatsApp flag irrelevant).
    assert response.status_code == 400
    assert "detail" in response.json()


def test_http_capture_sets_idempotency_key_and_dispatch_date(
    monkeypatch: pytest.MonkeyPatch,
    admin_client: TestClient,
    payment_db: Session,
) -> None:
    monkeypatch.setattr(
        "services.invoice_whatsapp_intent_service.dispatch_date_ist_for_now",
        lambda now=None: date(2026, 6, 2),
    )
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000008")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=True),
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    intent = payment_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    invoice = payment_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert intent.idempotency_key == f"vyon:invoice:{invoice.id}"
    assert intent.dispatch_date_ist == date(2026, 6, 2)
    assert intent.member_id == member.id


def test_http_partial_payment_with_flag_false(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000009")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json={
            "final_amount_received": 1050.0,
            "amount_paid_today": 400.0,
            "payment_mode": "cash",
            "send_invoice_on_whatsapp": False,
        },
        headers=_auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "partial"
    assert payment_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_http_payment_requires_admin_auth(admin_client: TestClient, payment_db: Session) -> None:
    plan = _seed_plan(payment_db)
    member = _seed_member(payment_db, "9200000005")
    sub, _ = SubscriptionService(payment_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    response = admin_client.post(
        f"/api/admin/subscriptions/{sub.id}/payment",
        json=_payment_body(send_invoice_on_whatsapp=False),
    )
    assert response.status_code == 401