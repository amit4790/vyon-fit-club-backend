"""Welcome vs renewal classification — lifecycle queue ordering (W2)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy.orm import Session

from core.membership_lifecycle import ASSIGNMENT_INTENT_RENEW, STATUS_ACTIVE, STATUS_EXPIRED, STATUS_SCHEDULED
from models import Member, MembershipPlan, MembershipSubscription
from services.membership_message_classification import RENEWAL, WELCOME, classify_membership_message_class

_TODAY = date.today()


def _plan(db: Session) -> MembershipPlan:
    plan = MembershipPlan(
        name="Classify Plan",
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
    db.add(plan)
    db.flush()
    return plan


def _member(db: Session, mobile: str) -> Member:
    member = Member(full_name="M", mobile_number=mobile, joined_at=_TODAY, status="active")
    db.add(member)
    db.flush()
    return member


def _subscription(
    db: Session,
    *,
    member_id: int,
    plan_id: int,
    start: date,
    end: date,
    status: str = STATUS_ACTIVE,
    resume_after: int | None = None,
) -> MembershipSubscription:
    row = MembershipSubscription(
        member_id=member_id,
        plan_id=plan_id,
        start_date=start,
        end_date=end,
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        payment_status="pending",
        status=status,
        resume_after_subscription_id=resume_after,
    )
    db.add(row)
    db.flush()
    return row


def test_only_subscription_is_welcome(db: Session) -> None:
    plan = _plan(db)
    member = _member(db, "9400000001")
    current = _subscription(db, member_id=member.id, plan_id=plan.id, start=_TODAY, end=_TODAY + timedelta(days=29))
    db.commit()

    assert (
        classify_membership_message_class(db, member_id=member.id, subscription_id=current.id) == WELCOME
    )


def test_genuine_prior_subscription_is_renewal(db: Session) -> None:
    plan = _plan(db)
    member = _member(db, "9400000002")
    earlier_start = _TODAY - timedelta(days=60)
    earlier = _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=earlier_start,
        end=_TODAY - timedelta(days=31),
        status=STATUS_EXPIRED,
    )
    current = _subscription(db, member_id=member.id, plan_id=plan.id, start=_TODAY, end=_TODAY + timedelta(days=29))
    db.commit()

    assert classify_membership_message_class(db, member_id=member.id, subscription_id=earlier.id) == WELCOME
    assert classify_membership_message_class(db, member_id=member.id, subscription_id=current.id) == RENEWAL


def test_future_scheduled_successor_does_not_make_current_welcome_a_renewal(db: Session) -> None:
    plan = _plan(db)
    member = _member(db, "9400000003")
    current_start = _TODAY
    current_end = _TODAY + timedelta(days=29)
    current = _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=current_start,
        end=current_end,
        status=STATUS_ACTIVE,
    )
    renew_start = current_end + timedelta(days=1)
    _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=renew_start,
        end=renew_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=current.id,
    )
    db.commit()

    assert (
        classify_membership_message_class(db, member_id=member.id, subscription_id=current.id) == WELCOME
    )


def test_orphan_future_scheduled_does_not_classify_active_as_renewal(db: Session) -> None:
    """Legacy/unlinked scheduled row (no resume_after) must not count against the active term."""
    plan = _plan(db)
    member = _member(db, "9400000005")
    current_end = _TODAY + timedelta(days=29)
    current = _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=_TODAY,
        end=current_end,
        status=STATUS_ACTIVE,
    )
    future_start = current_end + timedelta(days=1)
    _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=future_start,
        end=future_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=None,
    )
    db.commit()

    assert (
        classify_membership_message_class(db, member_id=member.id, subscription_id=current.id) == WELCOME
    )


def test_scheduled_renewal_on_anchor_is_renewal(db: Session) -> None:
    plan = _plan(db)
    member = _member(db, "9400000004")
    anchor_end = _TODAY + timedelta(days=29)
    anchor = _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=_TODAY,
        end=anchor_end,
        status=STATUS_ACTIVE,
    )
    renew_start = anchor_end + timedelta(days=1)
    scheduled = _subscription(
        db,
        member_id=member.id,
        plan_id=plan.id,
        start=renew_start,
        end=renew_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=anchor.id,
    )
    scheduled.assignment_intent = ASSIGNMENT_INTENT_RENEW
    db.commit()

    assert classify_membership_message_class(db, member_id=member.id, subscription_id=scheduled.id) == RENEWAL