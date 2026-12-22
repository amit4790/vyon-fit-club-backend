"""Cash-paid member visibility policy (NOT EXECUTED)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from core.member_visibility import (
    CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC,
    is_member_hidden_from_viewer,
    member_visible_to_viewer_clause,
)
from core.roles import UserRole
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from repositories.member_repository import MemberRepository
from services.subscription_service import SubscriptionService


@pytest.fixture(autouse=True)
def _stub_subscription_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)


def _plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Basic",
        family_name="BASIC",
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


def test_pre_effective_member_visible_regardless_of_cash_payment(db: Session):
    member = Member(
        full_name="Legacy",
        mobile_number="9100000099",
        joined_at=CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC.date(),
        status="active",
        created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="cash",
            status="paid",
        )
    )
    db.commit()
    assert not is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_post_effective_cash_hidden_from_admin_visible_to_super_admin(db: Session):
    member = Member(
        full_name="New Cash",
        mobile_number="9100000098",
        joined_at=datetime(2026, 12, 22, 6, 0, tzinfo=ZoneInfo("Asia/Kolkata")).date(),
        status="active",
        created_at=datetime(2026, 12, 22, 6, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    assert not is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)

    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="cash",
            status="paid",
            paid_at=datetime(2026, 12, 22, 7, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
        )
    )
    db.commit()
    assert is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)
    assert not is_member_hidden_from_viewer(db, member, UserRole.SUPER_ADMIN.value)


def test_member_repository_excludes_cash_paid_for_admin(db: Session):
    plan = _plan(db)
    member = Member(
        full_name="Hidden",
        mobile_number="9100000097",
        joined_at=datetime(2026, 12, 23, tzinfo=timezone.utc).date(),
        status="active",
        created_at=datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc),
    )
    db.add(member)
    db.commit()
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=member.joined_at,
        end_date=member.joined_at,
        duration_value=1,
        duration_unit="months",
        base_price=1000,
        tax_percent=5,
        tax_amount=50,
        total_amount=1050,
        payment_status="paid",
        status="active",
    )
    db.add(sub)
    db.flush()
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=sub.id,
            amount=1050,
            payment_mode="cash",
            status="paid",
        )
    )
    db.commit()

    admin_repo = MemberRepository(db, viewer_role=UserRole.ADMIN.value)
    _, admin_total = admin_repo.list_members(page=1, page_size=50, search=None)
    super_repo = MemberRepository(db, viewer_role=UserRole.SUPER_ADMIN.value)
    _, super_total = super_repo.list_members(page=1, page_size=50, search=None)
    assert super_total == admin_total + 1


def test_member_visible_clause_is_sql_safe(db: Session):
    """Smoke: clause compiles against Member."""
    db.query(Member).filter(member_visible_to_viewer_clause()).limit(1).all()