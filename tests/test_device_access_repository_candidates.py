"""SQL candidate selection for nightly disable and morning reactivation."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from database import Base
from models import Member, MembershipPlan, MembershipSubscription
from repositories.subscription_repository import SubscriptionRepository

_TABLES = [Member.__table__, MembershipPlan.__table__, MembershipSubscription.__table__]


@pytest.fixture()
def db() -> Session:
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


def _plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Monthly",
        family_name="MONTHLY",
        variant_name="Standard",
        duration_months=1,
        duration_days=30,
        duration_label="1 Month",
        base_price=1000,
        tax_percent=18,
        total_price=1180,
        price=1180,
        is_active=True,
    )
    db.add(plan)
    db.flush()
    return plan


def _member(
    db: Session,
    *,
    mobile_suffix: str,
    enabled: bool | None,
    grp: int | None,
) -> Member:
    member = Member(
        full_name=f"Member {mobile_suffix}",
        mobile_number=f"990000{mobile_suffix}",
        joined_at=date(2026, 1, 1),
        status="active",
        device_access_enabled=enabled,
        device_access_grp=grp,
    )
    db.add(member)
    db.flush()
    return member


def _effective_sub(db: Session, *, member_id: int, plan_id: int, today: date) -> None:
    db.add(
        MembershipSubscription(
            member_id=member_id,
            plan_id=plan_id,
            start_date=today - timedelta(days=1),
            end_date=today + timedelta(days=10),
            status="active",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
    )


def _expired_only_sub(db: Session, *, member_id: int, plan_id: int, today: date) -> None:
    db.add(
        MembershipSubscription(
            member_id=member_id,
            plan_id=plan_id,
            start_date=today - timedelta(days=40),
            end_date=today - timedelta(days=1),
            status="expired",
            payment_status="paid",
            base_price=1000,
            tax_percent=18,
            tax_amount=180,
            total_amount=1180,
        )
    )


class TestMorningDeactivatedCandidates:
    @pytest.mark.parametrize(
        "enabled,grp,expected",
        [
            (False, settings.device_access_group_denied, True),
            (False, None, True),
            (None, settings.device_access_group_denied, True),
            (None, None, False),
            (True, settings.device_access_group_active, False),
            (True, settings.device_access_group_denied, True),
        ],
        ids=[
            "false_grp2",
            "false_null_grp",
            "null_grp2",
            "null_null",
            "true_grp1",
            "true_grp2_inconsistent",
        ],
    )
    def test_known_deactivated_with_effective_membership(
        self,
        db: Session,
        enabled: bool | None,
        grp: int | None,
        expected: bool,
    ):
        today = date(2026, 12, 23)
        plan = _plan(db)
        member = _member(db, mobile_suffix="1001", enabled=enabled, grp=grp)
        _effective_sub(db, member_id=member.id, plan_id=plan.id, today=today)
        db.commit()

        ids = SubscriptionRepository(db).list_member_ids_deactivated_with_effective_membership(today)
        assert (member.id in ids) is expected


class TestNightlyDisableCandidates:
    @pytest.mark.parametrize(
        "enabled,grp,expected",
        [
            (False, settings.device_access_group_denied, False),
            (False, settings.device_access_group_active, True),
            (False, None, True),
            (True, settings.device_access_group_denied, True),
            (None, settings.device_access_group_denied, True),
            (None, None, True),
        ],
        ids=[
            "false_grp2",
            "false_grp1",
            "false_null_grp",
            "true_grp2",
            "null_grp2",
            "null_null",
        ],
    )
    def test_needs_device_disable_without_effective_membership(
        self,
        db: Session,
        enabled: bool | None,
        grp: int | None,
        expected: bool,
    ):
        today = date(2026, 12, 23)
        plan = _plan(db)
        member = _member(db, mobile_suffix="2001", enabled=enabled, grp=grp)
        _expired_only_sub(db, member_id=member.id, plan_id=plan.id, today=today)
        db.commit()

        ids = SubscriptionRepository(db).list_member_ids_needing_device_disable(today)
        assert (member.id in ids) is expected