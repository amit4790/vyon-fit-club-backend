"""W7 welcome outbox staged only after invoice PDF persistence (not executed unless authorized)."""

from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from business_outbox.event_types import BusinessEventType
from core.config import settings
from core.membership_lifecycle import ASSIGNMENT_INTENT_RENEW
from database import Base
from models import BusinessOutboxEvent, Invoice, InvoiceWhatsappDeliveryIntent, Member, MembershipPlan, User
from models.membership_subscription import MembershipSubscription
from schemas.invoice import CapturePaymentRequest
from services.invoice_service import InvoiceService
from services.membership_welcome_staging_service import (
    MembershipWelcomeStagingError,
    stage_membership_welcome_after_invoice_pdf_if_first_ever,
)
from services.subscription_service import SubscriptionService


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


@pytest.fixture(autouse=True)
def _no_device_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SubscriptionService, "_sync_device_access_for_members", lambda *a, **k: None)


@pytest.fixture()
def w7_inv_db(monkeypatch: pytest.MonkeyPatch) -> Session:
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


def _write_stub_pdf() -> str:
    fd, path = tempfile.mkstemp(suffix=".pdf")
    import os

    os.write(fd, b"%PDF-1.4\n%stub\n%%EOF\n")
    os.close(fd)
    return path


@pytest.fixture()
def stub_pdf_render(monkeypatch: pytest.MonkeyPatch):
    def _render(self, payload):  # noqa: ANN001
        return _write_stub_pdf()

    monkeypatch.setattr("services.invoice_service.InvoicePdfService.render_invoice_pdf", _render)


def _seed_plan_member(db: Session) -> tuple[MembershipPlan, Member]:
    plan = MembershipPlan(
        name="P",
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
    member = Member(full_name="A", mobile_number="9500000200", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.commit()
    return plan, member


def _assign(db: Session, member_id: int, plan_id: int):
    svc = SubscriptionService(db)
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        return svc.assign_subscription(member_id, plan_id, start_date=date.today())


def _capture(db: Session, subscription_id: int, *, send_whatsapp: bool = False):
    payload = CapturePaymentRequest(
        original_price=105,
        final_amount_received=105,
        amount_paid_today=105,
        payment_mode="cash",
        payment_date=date.today(),
        send_invoice_on_whatsapp=send_whatsapp,
    )
    return InvoiceService(db).capture_payment_for_subscription(
        subscription_id=subscription_id,
        payload=payload,
    )


def test_assignment_alone_stages_zero_welcome_events(w7_inv_db: Session) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    assert sub.id
    assert w7_inv_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


def test_payment_capture_stages_one_welcome_for_first_membership(
    w7_inv_db: Session,
    stub_pdf_render: None,
) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, sub.id)
    rows = w7_inv_db.execute(select(BusinessOutboxEvent)).scalars().all()
    welcome = [r for r in rows if r.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value]
    assert len(welcome) == 1
    assert welcome[0].payload["subscription_id"] == sub.id
    assert welcome[0].payload["member_id"] == member.id
    inv = w7_inv_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert welcome[0].payload["invoice_id"] == inv.id


def test_pdf_render_failure_stages_zero_welcome(w7_inv_db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "services.invoice_service.InvoicePdfService.render_invoice_pdf",
        lambda self, payload: (_ for _ in ()).throw(RuntimeError("pdf boom")),
    )
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    with pytest.raises(RuntimeError):
        _capture(w7_inv_db, sub.id)
    assert w7_inv_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    inv = w7_inv_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert (inv.invoice_pdf_path or "") == ""


def test_renewal_payment_capture_stages_zero_welcome(
    w7_inv_db: Session,
    stub_pdf_render: None,
) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    first, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, first.id)
    first_row = w7_inv_db.get(MembershipSubscription, first.id)
    first_row.status = "expired"
    w7_inv_db.commit()
    svc = SubscriptionService(w7_inv_db)
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        renew, _ = svc.assign_subscription(
            member.id,
            plan.id,
            start_date=date.today(),
            assignment_intent=ASSIGNMENT_INTENT_RENEW,
        )
    _capture(w7_inv_db, renew.id)
    welcome_count = w7_inv_db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value)
    ).scalar_one()
    assert welcome_count == 1


def test_duplicate_capture_does_not_duplicate_welcome(
    w7_inv_db: Session,
    stub_pdf_render: None,
) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, sub.id)
    _capture(w7_inv_db, sub.id)
    welcome_count = w7_inv_db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value)
    ).scalar_one()
    assert welcome_count == 1


def test_w7_welcome_outbox_without_whatsapp_checkbox_does_not_stage_invoice_intent(
    w7_inv_db: Session,
    stub_pdf_render: None,
) -> None:
    from business_outbox.event_types import BusinessEventType

    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, sub.id, send_whatsapp=False)
    welcome_count = w7_inv_db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value)
    ).scalar_one()
    intent_count = w7_inv_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert welcome_count == 1
    assert intent_count == 0


def test_invoice_whatsapp_intent_still_stages_when_enabled(
    w7_inv_db: Session,
    stub_pdf_render: None,
) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, sub.id, send_whatsapp=True)
    intent_count = w7_inv_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one()
    assert intent_count == 1


def test_welcome_staging_failure_rolls_back_payment_capture(
    w7_inv_db: Session,
    stub_pdf_render: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.membership_welcome_staging_service import MembershipWelcomeStagingError

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise MembershipWelcomeStagingError("outbox_failed")

    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        _boom,
    )
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    with pytest.raises(MembershipWelcomeStagingError):
        _capture(w7_inv_db, sub.id, send_whatsapp=True)
    inv = w7_inv_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert inv.status == "pending"
    assert w7_inv_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    assert w7_inv_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_missing_pdf_file_on_disk_rolls_back_and_skips_staging(
    w7_inv_db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.invoice_service import InvoiceNotFoundError

    missing_path = tmp_path / "missing-invoice.pdf"
    assert not missing_path.exists()
    missing = str(missing_path)

    monkeypatch.setattr(
        "services.invoice_service.InvoicePdfService.render_invoice_pdf",
        lambda self, payload: missing,  # noqa: ARG005
    )
    stage_mock = MagicMock()
    monkeypatch.setattr(
        "services.invoice_service.stage_membership_welcome_after_invoice_pdf_if_first_ever",
        stage_mock,
    )

    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    with pytest.raises(InvoiceNotFoundError):
        _capture(w7_inv_db, sub.id, send_whatsapp=True)

    stage_mock.assert_not_called()
    inv = w7_inv_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    assert inv.status == "pending"
    assert (inv.invoice_pdf_path or "") == ""
    assert w7_inv_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    assert w7_inv_db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one() == 0


def test_retry_after_pdf_failure_then_success_stages_once(
    w7_inv_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def _flaky_render(self, payload):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pdf transient")
        return _write_stub_pdf()

    monkeypatch.setattr("services.invoice_service.InvoicePdfService.render_invoice_pdf", _flaky_render)
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    with pytest.raises(RuntimeError):
        _capture(w7_inv_db, sub.id)
    assert w7_inv_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    _capture(w7_inv_db, sub.id)
    assert w7_inv_db.execute(
        select(func.count())
        .select_from(BusinessOutboxEvent)
        .where(BusinessOutboxEvent.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value)
    ).scalar_one() == 1


def test_staging_rejects_invoice_member_mismatch(w7_inv_db: Session, stub_pdf_render: None) -> None:
    plan, member = _seed_plan_member(w7_inv_db)
    sub, _ = _assign(w7_inv_db, member.id, plan.id)
    _capture(w7_inv_db, sub.id)
    inv = w7_inv_db.execute(select(Invoice).where(Invoice.subscription_id == sub.id)).scalar_one()
    with pytest.raises(MembershipWelcomeStagingError):
        stage_membership_welcome_after_invoice_pdf_if_first_ever(
            w7_inv_db,
            member_id=member.id + 999,
            subscription_id=sub.id,
            invoice_id=inv.id,
        )