"""
PostgreSQL integration: nightly expiry must flush terminal status before pause resume.

Set MEMBERSHIP_PG_TEST_URL to a disposable Postgres database (not production).
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from core.membership_lifecycle import STATUS_ACTIVE, STATUS_EXPIRED, STATUS_PAUSED, end_date_for_remaining_days
from database import Base
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from services.subscription_service import SubscriptionService
from tests.test_phase_1_3_scheduled_sequencing import _member, _plan

_SUBSCRIPTION_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
]

_PG_URL = (os.environ.get("MEMBERSHIP_PG_TEST_URL") or "").strip()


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
    duration_value: int = 30,
) -> MembershipSubscription:
    return MembershipSubscription(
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
    )


@pytest.fixture()
def pg_db() -> Session:
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("MEMBERSHIP_PG_TEST_URL must be a postgresql URL")
    engine = create_engine(_PG_URL, poolclass=NullPool)
    Base.metadata.drop_all(bind=engine, tables=_SUBSCRIPTION_TABLES)
    Base.metadata.create_all(bind=engine, tables=_SUBSCRIPTION_TABLES)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine, tables=_SUBSCRIPTION_TABLES)
        engine.dispose()


@pytest.fixture(autouse=True)
def _stub_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: (0, 0),
    )


def test_nightly_expiry_flush_order_postgres(pg_db: Session, monkeypatch):
    """Partial unique index on Postgres: predecessor must be expired before pause resume commits."""
    plan = _plan(pg_db)
    member = _member(pg_db, "9420000098")
    run_date = date(2026, 12, 6)
    remaining = 7

    monkeypatch.setattr(
        "services.subscription_service.date",
        type("FixedDate", (), {"today": staticmethod(lambda: run_date)})(),
    )

    pred = _paid_sub(
        member_id=member.id,
        plan_id=plan.id,
        start=date(2026, 11, 5),
        end=date(2026, 12, 4),
        status=STATUS_ACTIVE,
    )
    pg_db.add(pred)
    pg_db.flush()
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
    pg_db.add(paused)
    pg_db.commit()

    SubscriptionService(pg_db).run_nightly_expired_membership_sync()

    pg_db.refresh(pred)
    pg_db.refresh(paused)
    assert pred.status == STATUS_EXPIRED
    assert paused.status == STATUS_ACTIVE
    assert paused.start_date == run_date
    assert paused.end_date == end_date_for_remaining_days(start=run_date, remaining_days=remaining)
    active_count = int(
        pg_db.execute(
            select(func.count(MembershipSubscription.id)).where(
                MembershipSubscription.member_id == member.id,
                MembershipSubscription.status == STATUS_ACTIVE,
            )
        ).scalar_one()
    )
    assert active_count == 1