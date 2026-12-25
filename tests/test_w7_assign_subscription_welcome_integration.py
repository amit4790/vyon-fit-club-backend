"""W7 assign_subscription integration for welcome outbox (not executed by agent)."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from database import Base
from models import BusinessOutboxEvent, Invoice, Member, MembershipPlan, User
from business_outbox.event_types import BusinessEventType
from services.subscription_service import SubscriptionService

_ORG = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"
_TABLES = [
    User.__table__,
    Member.__table__,
    MembershipPlan.__table__,
    Invoice.__table__,
    BusinessOutboxEvent.__table__,
]


@pytest.fixture()
def assign_db(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from models.membership_subscription import MembershipSubscription

    Base.metadata.create_all(bind=engine, tables=[* _TABLES, MembershipSubscription.__table__])
    session = sessionmaker(bind=engine)()

    with patch.object(SubscriptionService, "_sync_device_access_for_members", lambda *a, **k: None):
        yield session
    session.close()


def _service(db):
    return SubscriptionService(db)


def _assign(svc: SubscriptionService, member_id: int, plan_id: int):
    return svc.assign_subscription(member_id, plan_id, start_date=date.today())


def test_first_assign_commits_membership_invoice_and_welcome_outbox(assign_db) -> None:
    db = assign_db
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
    member = Member(full_name="A", mobile_number="9500000100", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.commit()
    svc = _service(db)
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        with patch.object(svc.notifier, "send_welcome") as send_welcome:
            sub, notifications = _assign(svc, member.id, plan.id)
    from models.membership_subscription import MembershipSubscription

    assert sub.id
    assert db.execute(select(func.count()).select_from(MembershipSubscription)).scalar_one() == 1
    assert db.execute(select(func.count()).select_from(Invoice)).scalar_one() == 1
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1
    row = db.execute(select(BusinessOutboxEvent)).scalar_one()
    assert row.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value
    assert row.aggregate_type == "membership_subscription"
    assert row.aggregate_id == str(sub.id)
    assert row.payload["subscription_id"] == sub.id
    assert row.payload["member_id"] == member.id
    assert row.payload["idempotency_key"] == f"vyon:membership-welcome:{sub.id}"
    send_welcome.assert_not_called()
    assert isinstance(notifications, list)


def test_renewal_assignment_does_not_stage_welcome(assign_db) -> None:
    db = assign_db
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
    member = Member(full_name="B", mobile_number="9500000102", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.commit()
    svc = _service(db)
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        with patch.object(svc.notifier, "send_welcome"):
            _assign(svc, member.id, plan.id)
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1
    from models.membership_subscription import MembershipSubscription

    first_sub = db.execute(select(MembershipSubscription)).scalar_one()
    first_sub.status = "expired"
    db.commit()
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        with patch.object(svc.notifier, "send_welcome"):
            _assign(svc, member.id, plan.id)
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_invoice_issued_notification_still_fires(assign_db) -> None:
    db = assign_db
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
    member = Member(full_name="C", mobile_number="9500000103", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.commit()
    svc = _service(db)
    from services.notification_service import DeliveryResult

    issued = MagicMock(
        return_value=[
            DeliveryResult(
                channel="email",
                target="member@example.com",
                status="sent",
                message="ok",
                mock_message_id="mock-1",
            ),
        ]
    )
    with patch.object(svc.notifier, "send_invoice_issued", issued):
        with patch.object(svc.notifier, "send_welcome"):
            _assign(svc, member.id, plan.id)
    issued.assert_called_once()


def test_staging_failure_rolls_back_assignment(assign_db, monkeypatch: pytest.MonkeyPatch) -> None:
    db = assign_db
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
    member = Member(full_name="A", mobile_number="9500000101", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.commit()

    from services import membership_welcome_staging_service as staging

    def _boom(*args, **kwargs):
        raise staging.MembershipWelcomeStagingError("outbox_failed")

    monkeypatch.setattr(staging, "stage_membership_welcome_on_assignment_if_first_ever", _boom)
    svc = _service(db)
    with pytest.raises(staging.MembershipWelcomeStagingError):
        _assign(svc, member.id, plan.id)
    from models.membership_subscription import MembershipSubscription

    assert db.execute(select(func.count()).select_from(MembershipSubscription)).scalar_one() == 0
    assert db.execute(select(func.count()).select_from(Invoice)).scalar_one() == 0
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0