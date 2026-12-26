"""W7 assign_subscription — no welcome outbox until invoice PDF (not executed by agent)."""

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


def test_assign_commits_membership_and_invoice_without_welcome_outbox(assign_db) -> None:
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
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    send_welcome.assert_not_called()
    assert isinstance(notifications, list)


def test_renewal_assignment_alone_stages_no_welcome(assign_db) -> None:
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
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0
    from models.membership_subscription import MembershipSubscription

    first_sub = db.execute(select(MembershipSubscription)).scalar_one()
    first_sub.status = "expired"
    db.commit()
    with patch.object(svc.notifier, "send_invoice_issued", return_value=[]):
        with patch.object(svc.notifier, "send_welcome"):
            _assign(svc, member.id, plan.id)
    assert db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 0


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