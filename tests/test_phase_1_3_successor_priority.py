"""Successor priority: pause resume wins over scheduled activation on the same predecessor."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.membership_lifecycle import (
    ASSIGNMENT_INTENT_NEW,
    ASSIGNMENT_INTENT_RENEW,
    STATUS_ACTIVE,
    STATUS_CANCELLED,
    STATUS_EXPIRED,
    STATUS_PAUSED,
    STATUS_SCHEDULED,
    end_date_for_remaining_days,
)
from models import MembershipSubscription
from services.membership_lifecycle_service import MembershipLifecycleService
from services.subscription_service import SubscriptionService
from tests.test_phase_1_3_scheduled_sequencing import _member, _plan


@pytest.fixture(autouse=True)
def _stub_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: (0, 0),
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)


def _assert_expired_pause_metadata_cleared(row: MembershipSubscription) -> None:
    assert row.status == STATUS_EXPIRED
    assert row.resume_after_subscription_id is None
    assert row.paused_at is None
    assert row.remaining_days is None


def _active_count(db: Session, member_id: int) -> int:
    return int(
        db.execute(
            select(func.count(MembershipSubscription.id)).where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.status == STATUS_ACTIVE,
            )
        ).scalar_one()
    )


def _row(db: Session, subscription_id: int) -> MembershipSubscription:
    row = db.get(MembershipSubscription, subscription_id)
    assert row is not None
    return row


def _paid_sub(
    *,
    member_id: int,
    plan_id: int,
    start: date,
    end: date,
    status: str,
    remaining_days: int | None = None,
    resume_after: int | None = None,
    paused_at: datetime | None = None,
    created_at: datetime | None = None,
    duration_value: int = 30,
    assignment_intent: str | None = None,
) -> MembershipSubscription:
    row = MembershipSubscription(
        member_id=member_id,
        plan_id=plan_id,
        start_date=start,
        end_date=end,
        duration_value=duration_value,
        duration_unit="days",
        base_price=1000,
        tax_percent=5,
        tax_amount=50,
        total_amount=1050,
        payment_status="paid",
        status=status,
        remaining_days=remaining_days,
        resume_after_subscription_id=resume_after,
        paused_at=paused_at,
        assignment_intent=assignment_intent,
    )
    if created_at is not None:
        row.created_at = created_at
    return row


def test_resume_from_pause_zero_remaining_clears_pause_metadata(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000012")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_EXPIRED,
        duration_value=5,
    )
    db.add(pred)
    db.flush()
    paused = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=40),
        end=today - timedelta(days=11),
        status=STATUS_PAUSED,
        remaining_days=0,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    db.add(paused)
    db.commit()
    db.refresh(paused)

    MembershipLifecycleService(db).resume_subscription_from_pause(paused, today=today)
    db.commit()
    db.refresh(paused)
    _assert_expired_pause_metadata_cleared(paused)


def test_resume_from_pause_none_remaining_clears_pause_metadata(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000013")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_EXPIRED,
        duration_value=5,
    )
    db.add(pred)
    db.flush()
    paused = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=40),
        end=today - timedelta(days=11),
        status=STATUS_PAUSED,
        remaining_days=None,
        resume_after=pred.id,
        paused_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    db.add(paused)
    db.commit()
    db.refresh(paused)

    MembershipLifecycleService(db).resume_subscription_from_pause(paused, today=today)
    db.commit()
    db.refresh(paused)
    _assert_expired_pause_metadata_cleared(paused)


def test_convert_basic_pt_renew_pt_expire_resumes_pause_relinks_scheduled(db: Session):
    basic_plan = _plan(db, "VYON BASIC", 1)
    pt_plan = _plan(db, "VYON ADVANCE PT", 1)
    member = _member(db, "9410000001")
    today = date.today()
    svc = SubscriptionService(db)

    basic_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=basic_plan.id,
        start_date=today - timedelta(days=20),
        duration_value=40,
        duration_unit="days",
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    pt_resp, _ = svc.convert_membership(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=today,
        duration_value=14,
        duration_unit="days",
    )
    pt_row = _row(db, pt_resp.id)
    renew_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=pt_row.end_date + timedelta(days=1),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
        duration_value=14,
        duration_unit="days",
    )
    renew = _row(db, renew_resp.id)
    assert renew.status == STATUS_SCHEDULED
    assert renew.resume_after_subscription_id == pt_row.id

    pt_row.end_date = today - timedelta(days=1)
    db.commit()

    result = svc.run_nightly_expired_membership_sync()
    assert int(result["subscriptions_marked_expired"]) >= 1

    basic = _row(db, basic_resp.id)
    pt_row = _row(db, pt_resp.id)
    renew = _row(db, renew_resp.id)
    assert pt_row.status == STATUS_EXPIRED
    assert basic.status == STATUS_ACTIVE
    assert renew.status == STATUS_SCHEDULED
    assert renew.resume_after_subscription_id == basic.id
    assert _active_count(db, member.id) == 1


def test_convert_basic_pt_renew_pt_cancel_resumes_pause_relinks_scheduled(db: Session):
    basic_plan = _plan(db, "VYON BASIC", 1)
    pt_plan = _plan(db, "VYON ADVANCE PT", 1)
    member = _member(db, "9410000002")
    today = date.today()
    svc = SubscriptionService(db)

    basic_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=basic_plan.id,
        start_date=today - timedelta(days=10),
        duration_value=40,
        duration_unit="days",
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    pt_resp, _ = svc.convert_membership(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=today,
        duration_value=14,
        duration_unit="days",
    )
    pt_row = _row(db, pt_resp.id)
    renew_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=pt_row.end_date + timedelta(days=1),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
        duration_value=14,
        duration_unit="days",
    )

    cancelled = svc.cancel_subscription(pt_resp.id)
    assert cancelled.status == STATUS_CANCELLED

    basic = _row(db, basic_resp.id)
    pt_row = _row(db, pt_resp.id)
    renew = _row(db, renew_resp.id)
    assert pt_row.status == STATUS_CANCELLED
    assert basic.status == STATUS_ACTIVE
    assert renew.status == STATUS_SCHEDULED
    assert renew.resume_after_subscription_id == basic.id
    assert _active_count(db, member.id) == 1


def test_multiple_paused_and_scheduled_waiters_relink_to_pause_tail(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000003")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=5,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)

    p1 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=90),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=20,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    p2 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=60),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=10,
        resume_after=pred.id,
        paused_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    s1_start = today + timedelta(days=1)
    s1 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=s1_start,
        end=s1_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        created_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    s2 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=s1_start + timedelta(days=30),
        end=s1_start + timedelta(days=59),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        created_at=datetime(2026, 3, 2, tzinfo=timezone.utc),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    db.add_all([p1, p2, s1, s2])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(s1)
    db.refresh(s2)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()

    db.refresh(pred)
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(s1)
    db.refresh(s2)
    assert pred.status == STATUS_EXPIRED
    assert p1.status == STATUS_ACTIVE
    assert p2.status == STATUS_PAUSED
    assert p2.resume_after_subscription_id == p1.id
    assert p2.remaining_days == 10
    assert s1.status == STATUS_SCHEDULED
    assert s2.status == STATUS_SCHEDULED
    assert s1.resume_after_subscription_id == p2.id
    assert s2.resume_after_subscription_id == s1.id
    assert _active_count(db, member.id) == 1


def test_expiry_with_only_scheduled_waiters_activates_head(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000004")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=10),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=10,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)
    sched_start = today - timedelta(days=5)
    sched = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=sched_start,
        end=sched_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    db.add(sched)
    db.commit()
    db.refresh(sched)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()
    db.refresh(pred)
    db.refresh(sched)
    assert pred.status == STATUS_EXPIRED
    assert sched.status == STATUS_ACTIVE
    assert sched.start_date == today
    assert _active_count(db, member.id) == 1


def test_expiry_with_only_paused_waiters_resumes_head(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000005")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=5,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)
    paused = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=40),
        end=today - timedelta(days=11),
        status=STATUS_PAUSED,
        remaining_days=12,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    db.add(paused)
    db.commit()
    db.refresh(paused)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()
    db.refresh(pred)
    db.refresh(paused)
    assert pred.status == STATUS_EXPIRED
    assert paused.status == STATUS_ACTIVE
    assert paused.remaining_days is None
    assert _active_count(db, member.id) == 1


def test_convert_without_renew_still_resumes_leftover(db: Session):
    basic_plan = _plan(db, "VYON BASIC", 1)
    pt_plan = _plan(db, "VYON ADVANCE PT", 1)
    member = _member(db, "9410000006")
    today = date.today()
    svc = SubscriptionService(db)

    basic_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=basic_plan.id,
        start_date=today - timedelta(days=5),
        duration_value=20,
        duration_unit="days",
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    pt_resp, _ = svc.convert_membership(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=today,
        duration_value=5,
        duration_unit="days",
    )
    pt_row = _row(db, pt_resp.id)
    pt_row.end_date = today - timedelta(days=1)
    db.commit()

    svc.run_nightly_expired_membership_sync()
    basic = _row(db, basic_resp.id)
    pt_row = _row(db, pt_resp.id)
    assert pt_row.status == STATUS_EXPIRED
    assert basic.status == STATUS_ACTIVE
    assert _active_count(db, member.id) == 1


def test_renew_only_stack_still_activates_after_expiry(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000007")
    today = date.today()
    svc = SubscriptionService(db)
    current, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=today - timedelta(days=10),
        duration_value=10,
        duration_unit="days",
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    current_row = _row(db, current.id)
    current_row.end_date = today + timedelta(days=5)
    db.commit()
    renew_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=today,
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
        duration_value=10,
        duration_unit="days",
    )
    renew = _row(db, renew_resp.id)
    assert renew.status == STATUS_SCHEDULED
    assert renew.resume_after_subscription_id == current.id

    current_row.end_date = today - timedelta(days=1)
    db.commit()
    svc.run_nightly_expired_membership_sync()

    current_row = _row(db, current.id)
    renew = _row(db, renew_resp.id)
    assert current_row.status == STATUS_EXPIRED
    assert renew.status == STATUS_ACTIVE
    assert _active_count(db, member.id) == 1


def test_nightly_expiry_retry_is_idempotent_after_pause_relink(db: Session):
    basic_plan = _plan(db, "VYON BASIC", 1)
    pt_plan = _plan(db, "VYON ADVANCE PT", 1)
    member = _member(db, "9410000008")
    today = date.today()
    svc = SubscriptionService(db)

    basic_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=basic_plan.id,
        start_date=today - timedelta(days=20),
        duration_value=40,
        duration_unit="days",
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    pt_resp, _ = svc.convert_membership(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=today,
        duration_value=14,
        duration_unit="days",
    )
    pt_row = _row(db, pt_resp.id)
    renew_resp, _ = svc.assign_subscription(
        member_id=member.id,
        plan_id=pt_plan.id,
        start_date=pt_row.end_date + timedelta(days=1),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
        duration_value=14,
        duration_unit="days",
    )
    pt_row.end_date = today - timedelta(days=1)
    db.commit()

    svc.run_nightly_expired_membership_sync()
    basic = _row(db, basic_resp.id)
    first_end = basic.end_date
    first_start = basic.start_date
    renew = _row(db, renew_resp.id)
    first_resume_after = renew.resume_after_subscription_id

    svc.run_nightly_expired_membership_sync()
    basic = _row(db, basic_resp.id)
    renew = _row(db, renew_resp.id)
    pt_row = _row(db, pt_resp.id)
    assert pt_row.status == STATUS_EXPIRED
    assert basic.status == STATUS_ACTIVE
    assert basic.start_date == first_start
    assert basic.end_date == first_end
    assert renew.status == STATUS_SCHEDULED
    assert renew.resume_after_subscription_id == first_resume_after == basic.id
    assert _active_count(db, member.id) == 1


def test_first_paused_zero_second_resumes_scheduled_waits_on_second(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000010")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=5,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)

    p1 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=90),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=0,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    p2 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=60),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=15,
        resume_after=pred.id,
        paused_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    sched_start = today - timedelta(days=2)
    sched = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=sched_start,
        end=sched_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    db.add_all([p1, p2, sched])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(sched)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()
    db.refresh(pred)
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(sched)

    assert pred.status == STATUS_EXPIRED
    _assert_expired_pause_metadata_cleared(p1)
    assert p2.status == STATUS_ACTIVE
    assert sched.status == STATUS_SCHEDULED
    assert sched.resume_after_subscription_id == p2.id
    assert _active_count(db, member.id) == 1


def test_all_paused_zero_remaining_scheduled_activates(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000011")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=5,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)

    p1 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=90),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=0,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    p2 = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=60),
        end=today - timedelta(days=20),
        status=STATUS_PAUSED,
        remaining_days=0,
        resume_after=pred.id,
        paused_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )
    sched_start = today - timedelta(days=2)
    sched = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=sched_start,
        end=sched_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    db.add_all([p1, p2, sched])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(sched)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()
    db.refresh(pred)
    db.refresh(p1)
    db.refresh(p2)
    db.refresh(sched)

    assert pred.status == STATUS_EXPIRED
    _assert_expired_pause_metadata_cleared(p1)
    _assert_expired_pause_metadata_cleared(p2)
    assert sched.status == STATUS_ACTIVE
    assert _active_count(db, member.id) == 1


def test_zero_remaining_paused_does_not_block_scheduled_activation(db: Session):
    plan = _plan(db)
    member = _member(db, "9410000009")
    today = date.today()
    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=5),
        end=today - timedelta(days=1),
        status=STATUS_ACTIVE,
        duration_value=5,
    )
    db.add(pred)
    db.commit()
    db.refresh(pred)
    paused = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=today - timedelta(days=40),
        end=today - timedelta(days=11),
        status=STATUS_PAUSED,
        remaining_days=0,
        resume_after=pred.id,
        paused_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    sched_start = today - timedelta(days=2)
    sched = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=sched_start,
        end=sched_start + timedelta(days=29),
        status=STATUS_SCHEDULED,
        resume_after=pred.id,
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    db.add_all([paused, sched])
    db.commit()
    db.refresh(paused)
    db.refresh(sched)

    MembershipLifecycleService(db).complete_subscription_and_continue(pred, today=today)
    db.commit()
    db.refresh(pred)
    db.refresh(paused)
    db.refresh(sched)
    assert pred.status == STATUS_EXPIRED
    _assert_expired_pause_metadata_cleared(paused)
    assert sched.status == STATUS_ACTIVE
    assert _active_count(db, member.id) == 1


def test_nightly_expiry_overdue_active_resumes_paused_member98_pattern(db: Session, monkeypatch):
    """
    Production member-98 pattern (2026-12-06): overdue active + paused waiter with 7 days.
    Uses run_nightly_expired_membership_sync commit path (autoflush=False, partial unique index).
    """
    plan = _plan(db)
    member = _member(db, "9410000098")
    run_date = date(2026, 12, 6)
    predecessor_end = date(2026, 12, 4)
    remaining = 7

    monkeypatch.setattr(
        "services.subscription_service.date",
        type("FixedDate", (), {"today": staticmethod(lambda: run_date)})(),
    )

    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=date(2026, 11, 5),
        end=predecessor_end,
        status=STATUS_ACTIVE,
        duration_value=30,
    )
    db.add(pred)
    db.flush()
    paused = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=date(2026, 8, 4),
        end=date(2026, 12, 3),
        status=STATUS_PAUSED,
        remaining_days=remaining,
        resume_after=pred.id,
        paused_at=datetime(2026, 11, 27, 7, 11, 18, tzinfo=timezone.utc),
    )
    db.add(paused)
    db.commit()
    db.refresh(pred)
    db.refresh(paused)

    SubscriptionService(db).run_nightly_expired_membership_sync()

    db.refresh(pred)
    db.refresh(paused)
    assert pred.status == STATUS_EXPIRED
    assert paused.status == STATUS_ACTIVE
    assert paused.start_date == run_date
    assert paused.end_date == end_date_for_remaining_days(start=run_date, remaining_days=remaining)
    assert paused.resume_after_subscription_id is None
    assert paused.remaining_days is None
    assert _active_count(db, member.id) == 1
