"""Cash-paid member visibility policy (NOT EXECUTED)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from core.member_visibility import (
    CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC,
    is_member_hidden_from_viewer,
    member_visible_to_viewer_clause,
)
from core.roles import UserRole
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from repositories.member_repository import MemberRepository
from routes.admin import get_member_subscriptions
from services.member_service import MemberNotFoundError
from services.subscription_service import SubscriptionService


@pytest.fixture(autouse=True)
def _stub_subscription_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)


def _post_effective_member(db: Session) -> Member:
    member = Member(
        full_name="Post Policy",
        mobile_number="9100000096",
        joined_at=datetime(2026, 12, 23, tzinfo=timezone.utc).date(),
        status="active",
        created_at=datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc),
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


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
            payment_date=date(2026, 12, 22),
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


def test_initial_partial_cash_then_full_upi_invoice_stays_hidden(db: Session):
    """paid_at on the later full invoice must not override earlier partial cash capture."""
    member = _post_effective_member(db)
    day_partial = date(2026, 12, 23)
    day_full = date(2026, 12, 28)
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="cash",
            status="partial",
            payment_date=day_partial,
            paid_at=None,
            issued_at=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc),
        )
    )
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="upi",
            status="paid",
            payment_date=day_full,
            paid_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            issued_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        )
    )
    db.commit()
    assert is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_initial_partial_upi_then_full_cash_invoice_stays_visible(db: Session):
    member = _post_effective_member(db)
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="upi",
            status="partial",
            payment_date=date(2026, 12, 23),
            paid_at=None,
            issued_at=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc),
        )
    )
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="cash",
            status="paid",
            payment_date=date(2026, 12, 30),
            paid_at=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc),
            issued_at=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc),
        )
    )
    db.commit()
    assert not is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_same_payment_date_uses_issued_at_and_id_tiebreak(db: Session):
    member = _post_effective_member(db)
    shared_day = date(2026, 12, 24)
    earlier_issued = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    later_issued = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    inv_upi = Invoice(
        member_id=member.id,
        subscription_id=1,
        amount=500,
        payment_mode="upi",
        status="partial",
        payment_date=shared_day,
        paid_at=None,
        issued_at=earlier_issued,
    )
    inv_cash = Invoice(
        member_id=member.id,
        subscription_id=1,
        amount=500,
        payment_mode="cash",
        status="partial",
        payment_date=shared_day,
        paid_at=None,
        issued_at=later_issued,
    )
    db.add(inv_upi)
    db.add(inv_cash)
    db.commit()
    assert not is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_same_payment_date_and_issued_at_uses_lower_id(db: Session):
    member = _post_effective_member(db)
    shared_day = date(2026, 12, 25)
    shared_issued = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=500,
            payment_mode="cash",
            status="partial",
            payment_date=shared_day,
            paid_at=None,
            issued_at=shared_issued,
        )
    )
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=500,
            payment_mode="upi",
            status="partial",
            payment_date=shared_day,
            paid_at=None,
            issued_at=shared_issued,
        )
    )
    db.commit()
    invoices = (
        db.query(Invoice)
        .filter(Invoice.member_id == member.id)
        .order_by(Invoice.id.asc())
        .all()
    )
    assert len(invoices) == 2
    assert invoices[0].payment_mode == "cash"
    assert is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_null_payment_date_falls_back_to_issued_at_not_later_dated_invoice(db: Session):
    member = _post_effective_member(db)
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="cash",
            status="partial",
            payment_date=None,
            paid_at=None,
            issued_at=datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
        )
    )
    db.add(
        Invoice(
            member_id=member.id,
            subscription_id=1,
            amount=1000,
            payment_mode="upi",
            status="paid",
            payment_date=date(2026, 12, 29),
            paid_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
            issued_at=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
        )
    )
    db.commit()
    assert is_member_hidden_from_viewer(db, member, UserRole.ADMIN.value)


def test_get_member_subscriptions_hidden_member_returns_404():
    member_service = MagicMock()
    member_service.get_member_or_raise.side_effect = MemberNotFoundError("Member not found")
    sub_service = MagicMock()
    with pytest.raises(HTTPException) as exc:
        get_member_subscriptions(99, member_service=member_service, service=sub_service)
    assert exc.value.status_code == 404
    assert exc.value.detail == "Member not found"
    sub_service.get_member_subscriptions.assert_not_called()