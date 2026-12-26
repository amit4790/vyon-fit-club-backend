"""W7 — membership welcome outbox staging after invoice PDF (not executed by agent)."""

from __future__ import annotations

import os
import tempfile
from datetime import date, datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from business_outbox.event_types import BusinessEventType
from business_outbox.writer import BusinessOutboxConflictError, BusinessOutboxWriter
from business_outbox.membership_welcome_payload import validate_membership_welcome_payload
from core.config import settings
from database import Base
from models import BusinessOutboxEvent, Invoice, Member, MembershipPlan, MembershipSubscription
import services.membership_welcome_outbox_service as membership_welcome_outbox_service
from services.membership_welcome_outbox_service import (
    outbox_event_id_for_membership_welcome,
    stage_membership_welcome_outbox_event,
)
from services.membership_welcome_staging_service import (
    stage_membership_welcome_after_invoice_pdf_if_first_ever,
)

_ORG = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"
_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    BusinessOutboxEvent.__table__,
]


def _stub_pdf_path() -> str:
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.write(fd, b"%PDF-1.4\n%%EOF\n")
    os.close(fd)
    return path


@pytest.fixture()
def w7_db(monkeypatch: pytest.MonkeyPatch) -> Session:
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


def _seed_member_plan(db: Session) -> tuple[Member, MembershipPlan]:
    plan = MembershipPlan(
        name="W7",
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
    member = Member(full_name="W7", mobile_number="9500000777", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.flush()
    return member, plan


def test_first_subscription_stages_one_welcome_event(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    w7_db.add(sub)
    w7_db.flush()
    invoice = Invoice(
        member_id=member.id,
        subscription_id=sub.id,
        amount=105,
        original_price=105,
        status="paid",
        invoice_pdf_path=_stub_pdf_path(),
    )
    w7_db.add(invoice)
    w7_db.flush()
    event_id = stage_membership_welcome_after_invoice_pdf_if_first_ever(
        w7_db,
        member_id=member.id,
        subscription_id=sub.id,
        invoice_id=invoice.id,
    )
    assert event_id is not None
    w7_db.commit()
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1
    row = w7_db.execute(select(BusinessOutboxEvent)).scalar_one()
    assert row.event_type == BusinessEventType.MEMBERSHIP_WELCOME_REQUESTED.value
    validate_membership_welcome_payload(row.payload)


def test_renewal_subscription_does_not_stage_welcome(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    first = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 2, 1),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="expired",
        payment_status="paid",
    )
    w7_db.add(first)
    w7_db.flush()
    second = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    w7_db.add(second)
    w7_db.flush()
    invoice = Invoice(
        member_id=member.id,
        subscription_id=second.id,
        amount=105,
        original_price=105,
        status="paid",
        invoice_pdf_path=_stub_pdf_path(),
    )
    w7_db.add(invoice)
    w7_db.flush()
    assert (
        stage_membership_welcome_after_invoice_pdf_if_first_ever(
            w7_db,
            member_id=member.id,
            subscription_id=second.id,
            invoice_id=invoice.id,
        )
        is None
    )


def test_duplicate_staging_same_subscription_is_idempotent(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    w7_db.add(sub)
    w7_db.flush()
    key = f"vyon:membership-welcome:{sub.id}"
    org_uuid = UUID(_ORG)
    occurred_at = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
    e1 = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=occurred_at,
    )
    e2 = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=occurred_at,
    )
    assert e1 == e2 == outbox_event_id_for_membership_welcome(key)
    w7_db.commit()
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_restaging_welcome_different_occurred_at_is_idempotent(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    w7_db.add(sub)
    w7_db.flush()
    org_uuid = UUID(_ORG)
    e1 = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )
    e2 = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=datetime(2025, 7, 1, tzinfo=timezone.utc),
    )
    assert e1 == e2
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_restaging_welcome_incompatible_member_raises_conflict(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    other = Member(full_name="Other", mobile_number="9500000888", joined_at=date.today(), status="active")
    w7_db.add(other)
    w7_db.flush()
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    w7_db.add(sub)
    w7_db.flush()
    org_uuid = UUID(_ORG)
    stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
    )
    with pytest.raises(BusinessOutboxConflictError):
        stage_membership_welcome_outbox_event(
            w7_db,
            organization_id=org_uuid,
            member_id=other.id,
            subscription_id=sub.id,
        )


def _subscription_row(db: Session, member: Member, plan: MembershipPlan) -> MembershipSubscription:
    sub = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
        status="active",
        payment_status="paid",
    )
    db.add(sub)
    db.flush()
    return sub


def test_outbox_writer_conflict_recovery_ignores_occurred_at_mismatch(
    w7_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-insert miss + writer strict envelope match failure still replays logically same welcome."""
    member, plan = _seed_member_plan(w7_db)
    sub = _subscription_row(w7_db, member, plan)
    org_uuid = UUID(_ORG)
    t1 = datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2025, 9, 1, 18, 30, tzinfo=timezone.utc)
    event_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=t1,
    )
    w7_db.commit()

    real_lookup = membership_welcome_outbox_service._lookup_welcome_outbox_by_event_id
    lookup_calls = {"n": 0}

    def _miss_preinsert_lookup_once(session: Session, eid: UUID) -> BusinessOutboxEvent | None:
        lookup_calls["n"] += 1
        if lookup_calls["n"] == 1:
            return None
        return real_lookup(session, eid)

    monkeypatch.setattr(
        membership_welcome_outbox_service,
        "_lookup_welcome_outbox_by_event_id",
        _miss_preinsert_lookup_once,
    )

    replay_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=t2,
    )
    assert replay_id == event_id
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_simulated_concurrent_insert_unique_violation_recovers(
    w7_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Miss pre-insert and writer pre-insert lookups; duplicate flush reproduces writer conflict recovery."""
    member, plan = _seed_member_plan(w7_db)
    sub = _subscription_row(w7_db, member, plan)
    org_uuid = UUID(_ORG)
    t1 = datetime(2025, 2, 1, tzinfo=timezone.utc)
    t2 = datetime(2025, 10, 1, tzinfo=timezone.utc)
    event_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=t1,
    )
    w7_db.commit()

    real_welcome_lookup = membership_welcome_outbox_service._lookup_welcome_outbox_by_event_id
    welcome_calls = {"n": 0}

    def _welcome_lookup_miss_once(session: Session, eid: UUID) -> BusinessOutboxEvent | None:
        welcome_calls["n"] += 1
        if welcome_calls["n"] == 1:
            return None
        return real_welcome_lookup(session, eid)

    monkeypatch.setattr(
        membership_welcome_outbox_service,
        "_lookup_welcome_outbox_by_event_id",
        _welcome_lookup_miss_once,
    )

    real_writer_lookup = BusinessOutboxWriter._lookup_row_by_event_id
    writer_calls = {"n": 0}

    def _writer_lookup_miss_once(self: BusinessOutboxWriter, eid: UUID) -> BusinessOutboxEvent | None:
        writer_calls["n"] += 1
        if writer_calls["n"] == 1:
            return None
        return real_writer_lookup(self, eid)

    monkeypatch.setattr(BusinessOutboxWriter, "_lookup_row_by_event_id", _writer_lookup_miss_once)

    replay_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=t2,
    )
    assert replay_id == event_id
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1


def test_replay_rejects_incompatible_correlation_id(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = _subscription_row(w7_db, member, plan)
    org_uuid = UUID(_ORG)
    stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=datetime(2025, 3, 1, tzinfo=timezone.utc),
    )
    row = w7_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.correlation_id = uuid4()
    w7_db.flush()
    with pytest.raises(BusinessOutboxConflictError):
        stage_membership_welcome_outbox_event(
            w7_db,
            organization_id=org_uuid,
            member_id=member.id,
            subscription_id=sub.id,
            occurred_at=datetime(2025, 11, 1, tzinfo=timezone.utc),
        )


def test_replay_rejects_non_null_causation_id(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = _subscription_row(w7_db, member, plan)
    org_uuid = UUID(_ORG)
    stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=datetime(2025, 4, 1, tzinfo=timezone.utc),
    )
    row = w7_db.execute(select(BusinessOutboxEvent)).scalar_one()
    row.causation_id = uuid4()
    w7_db.flush()
    with pytest.raises(BusinessOutboxConflictError):
        stage_membership_welcome_outbox_event(
            w7_db,
            organization_id=org_uuid,
            member_id=member.id,
            subscription_id=sub.id,
            occurred_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
        )


def test_replay_accepts_different_occurred_at_when_metadata_matches(w7_db: Session) -> None:
    member, plan = _seed_member_plan(w7_db)
    sub = _subscription_row(w7_db, member, plan)
    org_uuid = UUID(_ORG)
    first_at = datetime(2025, 5, 1, 8, 0, tzinfo=timezone.utc)
    second_at = datetime(2026, 1, 15, 20, 45, tzinfo=timezone.utc)
    event_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=first_at,
    )
    row = w7_db.execute(select(BusinessOutboxEvent)).scalar_one()
    stored_occurred_at = row.occurred_at
    replay_id = stage_membership_welcome_outbox_event(
        w7_db,
        organization_id=org_uuid,
        member_id=member.id,
        subscription_id=sub.id,
        occurred_at=second_at,
    )
    assert replay_id == event_id
    w7_db.refresh(row)
    assert row.occurred_at == stored_occurred_at
    assert w7_db.execute(select(func.count()).select_from(BusinessOutboxEvent)).scalar_one() == 1