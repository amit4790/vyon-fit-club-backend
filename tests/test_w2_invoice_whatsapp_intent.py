"""W2 — deferred invoice WhatsApp intent staging (not executed in CI agent by default)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from core.membership_lifecycle import ASSIGNMENT_INTENT_NEW, ASSIGNMENT_INTENT_RENEW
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
from routes.admin import capture_subscription_payment
from schemas.invoice import CapturePaymentRequest
from services.invoice_service import InvoiceService
from services.invoice_whatsapp_intent_service import (
    INTENT_STATE_PENDING,
    InvoiceWhatsappIntentConfigurationError,
    InvoiceWhatsappIntentError,
    dispatch_date_ist_for_now,
    invoice_whatsapp_idempotency_key,
    resolve_trusted_organization_id,
    stage_invoice_whatsapp_delivery_intent,
)
from business_outbox.event_types import BusinessEventType
from services.membership_message_classification import RENEWAL, WELCOME, classify_membership_message_class
from services.subscription_service import SubscriptionService
from tests.invoice_pdf_test_stub import patch_render_invoice_pdf_to_tmp

_ORG_UUID = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"


def _outbox_event_count(db: Session, event_type: BusinessEventType) -> int:
    return db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == event_type.value)
    ).scalar_one()

_PAYMENT_TABLES = [
    User.__table__,
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    InvoiceWhatsappDeliveryIntent.__table__,
    BusinessOutboxEvent.__table__,
]


@pytest.fixture(autouse=True)
def _stub_subscription_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)


@pytest.fixture(autouse=True)
def _stub_pdf_render(monkeypatch, tmp_path):
    patch_render_invoice_pdf_to_tmp(monkeypatch, tmp_path)


@pytest.fixture()
def w2_db(monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG_UUID)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine, tables=_PAYMENT_TABLES)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def _plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Monthly",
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


def _member(db: Session, mobile: str = "9100000001") -> Member:
    member = Member(full_name="Tester", mobile_number=mobile, joined_at=date.today(), status="active")
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def _subscription(db: Session, member: Member, plan: MembershipPlan, *, intent: str = ASSIGNMENT_INTENT_NEW):
    return SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=intent,
    )


def _capture(
    db: Session,
    subscription_id: int,
    *,
    send_invoice_on_whatsapp: bool | None = None,
) -> None:
    payload = CapturePaymentRequest(
        final_amount_received=1050.0,
        amount_paid_today=1050.0,
        payment_mode="cash",
    )
    if send_invoice_on_whatsapp is not None:
        payload = payload.model_copy(update={"send_invoice_on_whatsapp": send_invoice_on_whatsapp})
    InvoiceService(db).capture_payment_for_subscription(subscription_id=subscription_id, payload=payload)


def test_send_invoice_on_whatsapp_defaults_false(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db)
    sub, _ = _subscription(w2_db, member, plan)
    payload = CapturePaymentRequest(
        final_amount_received=1050.0,
        amount_paid_today=1050.0,
        payment_mode="cash",
    )
    assert payload.send_invoice_on_whatsapp is False


def test_explicit_false_creates_no_intent(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000002")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=False)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0


def test_true_stages_single_intent(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000003")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 1
    row = w2_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert row.invoice_id == invoice.id
    assert row.organization_id == UUID(_ORG_UUID)
    assert row.state == INTENT_STATE_PENDING
    assert row.idempotency_key == invoice_whatsapp_idempotency_key(invoice.id)


def test_intent_and_invoice_share_one_commit(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000004")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert invoice.status == "paid"
    intent = w2_db.execute(
        select(InvoiceWhatsappDeliveryIntent).where(InvoiceWhatsappDeliveryIntent.invoice_id == invoice.id)
    ).scalar_one()
    assert intent is not None


def test_staging_failure_rolls_back_payment(monkeypatch: pytest.MonkeyPatch, w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000005")
    sub, _ = _subscription(w2_db, member, plan)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    before_status = invoice.status

    def _boom(*_args, **_kwargs):
        raise InvoiceWhatsappIntentError("staging_failed")

    monkeypatch.setattr(
        "services.invoice_service.stage_invoice_whatsapp_delivery_intent",
        _boom,
    )
    with pytest.raises(InvoiceWhatsappIntentError):
        _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    w2_db.expire_all()
    invoice = w2_db.get(Invoice, invoice.id)
    assert invoice is not None
    assert invoice.status == before_status
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_first_subscription_classified_welcome(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000006")
    sub, _ = _subscription(w2_db, member, plan)
    assert (
        classify_membership_message_class(w2_db, member_id=member.id, subscription_id=sub.id) == WELCOME
    )


def test_prior_subscription_classified_renewal(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000007")
    first, _ = _subscription(w2_db, member, plan)
    first.status = "expired"
    w2_db.commit()
    second, _ = SubscriptionService(w2_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    assert (
        classify_membership_message_class(w2_db, member_id=member.id, subscription_id=second.id) == RENEWAL
    )


def test_repeat_staging_does_not_duplicate_or_reset_state(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000008")
    sub, _ = _subscription(w2_db, member, plan)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    first = stage_invoice_whatsapp_delivery_intent(
        w2_db,
        invoice_id=invoice.id,
        member_id=member.id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert first is not None
    first.state = "processing"
    first.retry_count = 2
    w2_db.flush()
    second = stage_invoice_whatsapp_delivery_intent(
        w2_db,
        invoice_id=invoice.id,
        member_id=member.id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert second is not None
    assert second.id == first.id
    assert second.state == "processing"
    assert second.retry_count == 2
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1


def test_missing_organization_uuid_fails_closed(monkeypatch: pytest.MonkeyPatch, w2_db: Session) -> None:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "")
    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        lambda *args, **kwargs: None,
    )
    plan, member = _plan(w2_db), _member(w2_db, "9100000009")
    sub, _ = _subscription(w2_db, member, plan)
    with pytest.raises(InvoiceWhatsappIntentConfigurationError):
        _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)


def test_malformed_organization_uuid_fails_closed(monkeypatch: pytest.MonkeyPatch, w2_db: Session) -> None:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "not-a-uuid")
    with pytest.raises(InvoiceWhatsappIntentConfigurationError):
        resolve_trusted_organization_id()


def test_dispatch_date_uses_asia_kolkata_boundary() -> None:
    # 2026-06-01 20:00 UTC → 2026-06-02 in IST
    boundary = datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc)
    assert dispatch_date_ist_for_now(boundary) == date(2026, 6, 2)
    earlier = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    assert dispatch_date_ist_for_now(earlier) == date(2026, 6, 1)


def test_capture_payment_response_unchanged_when_option_false(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000010")
    sub, _ = _subscription(w2_db, member, plan)
    captured = InvoiceService(w2_db).capture_payment_for_subscription(
        subscription_id=sub.id,
        payload=CapturePaymentRequest(
            final_amount_received=1050.0,
            amount_paid_today=1050.0,
            payment_mode="cash",
        ),
    )
    assert captured.status == "paid"
    assert captured.final_amount_received == pytest.approx(1050.0)


def test_route_maps_missing_org_to_503(monkeypatch: pytest.MonkeyPatch, w2_db: Session) -> None:
    monkeypatch.setattr(settings, "gms_vyon_organization_id", "")
    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        lambda *args, **kwargs: None,
    )
    plan, member = _plan(w2_db), _member(w2_db, "9100000011")
    sub, _ = _subscription(w2_db, member, plan)

    with pytest.raises(HTTPException) as exc:
        capture_subscription_payment(
            subscription_id=sub.id,
            payload=CapturePaymentRequest(
                final_amount_received=1050.0,
                amount_paid_today=1050.0,
                payment_mode="cash",
                send_invoice_on_whatsapp=True,
            ),
            service=InvoiceService(w2_db),
        )
    assert exc.value.status_code == 503


def test_welcome_on_capture_path(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000012")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    intent = w2_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert intent.membership_message_class == WELCOME


def test_sqlite_fixture_generates_intent_primary_key_without_explicit_id(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000020")
    sub, _ = _subscription(w2_db, member, plan)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    row = stage_invoice_whatsapp_delivery_intent(
        w2_db,
        invoice_id=invoice.id,
        member_id=member.id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert row is not None
    assert row.id is not None
    assert int(row.id) >= 1


def test_unrelated_integrity_error_is_not_treated_as_idempotent_duplicate(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000021")
    sub, _ = _subscription(w2_db, member, plan)
    with pytest.raises(InvoiceWhatsappIntentError):
        stage_invoice_whatsapp_delivery_intent(
            w2_db,
            invoice_id=9_999_999,
            member_id=member.id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_existing_intent_wrong_idempotency_key_raises_association_mismatch(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000025")
    sub, _ = _subscription(w2_db, member, plan)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    w2_db.add(
        InvoiceWhatsappDeliveryIntent(
            organization_id=UUID(_ORG_UUID),
            invoice_id=invoice.id,
            member_id=member.id,
            idempotency_key="vyon:invoice:corrupt",
            state=INTENT_STATE_PENDING,
            dispatch_date_ist=date.today(),
            membership_message_class=WELCOME,
        )
    )
    w2_db.commit()
    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            w2_db,
            invoice_id=invoice.id,
            member_id=member.id,
            subscription_id=sub.id,
            send_invoice_on_whatsapp=True,
        )


def test_existing_sent_intent_not_reset_on_repeat_staging(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000022")
    sub, _ = _subscription(w2_db, member, plan)
    invoice = w2_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    first = stage_invoice_whatsapp_delivery_intent(
        w2_db,
        invoice_id=invoice.id,
        member_id=member.id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert first is not None
    first.state = "sent"
    first.retry_count = 4
    w2_db.flush()
    again = stage_invoice_whatsapp_delivery_intent(
        w2_db,
        invoice_id=invoice.id,
        member_id=member.id,
        subscription_id=sub.id,
        send_invoice_on_whatsapp=True,
    )
    assert again is not None
    assert again.state == "sent"
    assert again.retry_count == 4


def test_capture_partial_payment_unchanged_when_flag_false(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000024")
    sub, _ = _subscription(w2_db, member, plan)
    captured = InvoiceService(w2_db).capture_payment_for_subscription(
        subscription_id=sub.id,
        payload=CapturePaymentRequest(
            final_amount_received=1050.0,
            amount_paid_today=500.0,
            payment_mode="cash",
            send_invoice_on_whatsapp=False,
        ),
    )
    assert captured.status == "partial"
    assert captured.outstanding_balance == pytest.approx(550.0)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0


def test_renewal_explicit_false_creates_no_intent(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000025")
    first, _ = _subscription(w2_db, member, plan)
    first.status = "expired"
    w2_db.commit()
    second, _ = SubscriptionService(w2_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    _capture(w2_db, second.id, send_invoice_on_whatsapp=False)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0


def test_omitted_checkbox_creates_no_intent(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000301")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 0


def test_welcome_intent_key_is_invoice_scoped_not_subscription(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000302")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    intent = w2_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert intent.idempotency_key.startswith("vyon:invoice:")
    assert "membership-welcome" not in intent.idempotency_key


def test_renewal_omitted_checkbox_creates_no_intent(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000303")
    first, _ = _subscription(w2_db, member, plan)
    first.status = "expired"
    w2_db.commit()
    second, _ = SubscriptionService(w2_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    _capture(w2_db, second.id)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_duplicate_capture_with_true_preserves_intent_and_invoice_outbox(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000304")
    sub, _ = _subscription(w2_db, member, plan)
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    intent = w2_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    intent.state = "sent"
    intent.retry_count = 2
    w2_db.commit()
    _capture(w2_db, sub.id, send_invoice_on_whatsapp=True)
    assert w2_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 1
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 1
    w2_db.refresh(intent)
    assert intent.state == "sent"
    assert intent.retry_count == 2


def test_renewal_on_capture_path(w2_db: Session) -> None:
    plan, member = _plan(w2_db), _member(w2_db, "9100000013")
    first, _ = _subscription(w2_db, member, plan)
    first.status = "expired"
    w2_db.commit()
    second, _ = SubscriptionService(w2_db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    _capture(w2_db, second.id, send_invoice_on_whatsapp=True)
    assert _outbox_event_count(w2_db, BusinessEventType.INVOICE_WHATSAPP_INTENT_STAGED) == 1
    intent = w2_db.execute(select(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert intent.membership_message_class == RENEWAL