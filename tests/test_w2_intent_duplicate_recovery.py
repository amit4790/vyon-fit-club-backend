"""W2 intent duplicate-constraint recovery (unit, SQLite — not executed in agent)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from core.config import settings
from database import Base
from models import Invoice, InvoiceWhatsappDeliveryIntent, Member, MembershipPlan, MembershipSubscription
import services.invoice_whatsapp_intent_service as intent_service
from services.invoice_whatsapp_intent_service import (
    INTENT_STATE_PENDING,
    UQ_INVOICE_WHATSAPP_INTENTS_IDEMPOTENCY,
    UQ_INVOICE_WHATSAPP_INTENTS_INVOICE,
    InvoiceWhatsappIntentError,
    _integrity_error_is_recoverable_intent_duplicate,
    _recover_intent_after_duplicate,
    invoice_whatsapp_idempotency_key,
    stage_invoice_whatsapp_delivery_intent,
)

_ORG = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"
_TABLES = [
    Member.__table__,
    MembershipPlan.__table__,
    MembershipSubscription.__table__,
    Invoice.__table__,
    InvoiceWhatsappDeliveryIntent.__table__,
]


@pytest.fixture()
def recovery_db(monkeypatch: pytest.MonkeyPatch) -> Session:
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


def _invoice_row(db: Session, invoice_id: int = 1, member_id: int = 1) -> None:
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
    member = Member(full_name="M", mobile_number="9111111111", joined_at=date.today(), status="active")
    db.add_all([plan, member])
    db.flush()
    sub = MembershipSubscription(
        id=1,
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        end_date=date.today(),
        base_price=100,
        tax_percent=5,
        tax_amount=5,
        total_amount=105,
    )
    invoice = Invoice(
        id=invoice_id,
        member_id=member_id,
        subscription_id=sub.id,
        amount=105,
        status="pending",
    )
    db.add_all([sub, invoice])
    db.commit()


@contextmanager
def _flush_raises(db: Session, message: str):
    original = db.flush

    def _boom(self=None, objects=None):
        raise IntegrityError("INSERT", {}, Exception(message))

    db.flush = _boom  # type: ignore[method-assign]
    try:
        yield
    finally:
        db.flush = original  # type: ignore[method-assign]


def _seed_committed_intent(
    db: Session,
    *,
    invoice_id: int,
    state: str = "processing",
    retry_count: int = 3,
    idempotency_key: str | None = None,
) -> InvoiceWhatsappDeliveryIntent:
    _invoice_row(db, invoice_id=invoice_id)
    key = idempotency_key or invoice_whatsapp_idempotency_key(invoice_id)
    existing = InvoiceWhatsappDeliveryIntent(
        organization_id=UUID(_ORG),
        invoice_id=invoice_id,
        member_id=1,
        idempotency_key=key,
        state=state,
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
        retry_count=retry_count,
    )
    db.add(existing)
    db.commit()
    db.refresh(existing)
    return existing


def _simulate_concurrent_insert_race(
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    *,
    duplicate_constraint_token: str,
) -> None:
    """Pre-select misses committed row; insert flush raises recognised duplicate violation."""
    real_lookup = intent_service._existing_intent_for_invoice
    lookup_calls = {"n": 0}

    def _miss_preselect_only(session: Session, invoice_id: int) -> InvoiceWhatsappDeliveryIntent | None:
        lookup_calls["n"] += 1
        if lookup_calls["n"] == 1:
            return None
        return real_lookup(session, invoice_id)

    monkeypatch.setattr(intent_service, "_existing_intent_for_invoice", _miss_preselect_only)

    real_flush = db.flush

    def _flush_duplicate_on_intent_insert(*args, **kwargs):
        if any(isinstance(obj, InvoiceWhatsappDeliveryIntent) for obj in db.new):
            raise IntegrityError("INSERT", {}, Exception(duplicate_constraint_token))
        return real_flush(*args, **kwargs)

    db.flush = _flush_duplicate_on_intent_insert  # type: ignore[method-assign]


def _intent_count(db: Session) -> int:
    return db.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one()


def test_recoverable_constraint_detection() -> None:
    inv = IntegrityError("x", {}, Exception(f"unique {UQ_INVOICE_WHATSAPP_INTENTS_INVOICE}"))
    idem = IntegrityError("x", {}, Exception(f"unique {UQ_INVOICE_WHATSAPP_INTENTS_IDEMPOTENCY}"))
    other = IntegrityError("x", {}, Exception("unique uq_members_mobile_number"))
    assert _integrity_error_is_recoverable_intent_duplicate(inv)
    assert _integrity_error_is_recoverable_intent_duplicate(idem)
    assert not _integrity_error_is_recoverable_intent_duplicate(other)


def test_invoice_unique_violation_recovery_returns_existing(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=10)
    key = invoice_whatsapp_idempotency_key(10)
    existing = InvoiceWhatsappDeliveryIntent(
        organization_id=UUID(_ORG),
        invoice_id=10,
        member_id=1,
        idempotency_key=key,
        state="processing",
        dispatch_date_ist=date.today(),
        membership_message_class="welcome",
        retry_count=3,
    )
    recovery_db.add(existing)
    recovery_db.commit()

    recovered = _recover_intent_after_duplicate(
        recovery_db,
        invoice_id=10,
        idempotency_key=key,
    )
    assert recovered.id == existing.id
    assert recovered.state == "processing"
    assert recovered.retry_count == 3


def test_idempotency_unique_violation_recovery_returns_existing(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=11)
    key = invoice_whatsapp_idempotency_key(11)
    existing = InvoiceWhatsappDeliveryIntent(
        organization_id=UUID(_ORG),
        invoice_id=11,
        member_id=1,
        idempotency_key=key,
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
        membership_message_class="renewal",
        retry_count=2,
    )
    recovery_db.add(existing)
    recovery_db.commit()

    recovered = _recover_intent_after_duplicate(
        recovery_db,
        invoice_id=11,
        idempotency_key=key,
    )
    assert recovered.retry_count == 2
    assert recovered.membership_message_class == "renewal"


def test_unrelated_unique_violation_not_recoverable(recovery_db: Session) -> None:
    err = IntegrityError("x", {}, Exception("UNIQUE constraint failed: members.mobile_number"))
    assert not _integrity_error_is_recoverable_intent_duplicate(err)


def test_both_lookups_return_same_record(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=13)
    key = invoice_whatsapp_idempotency_key(13)
    existing = InvoiceWhatsappDeliveryIntent(
        organization_id=UUID(_ORG),
        invoice_id=13,
        member_id=1,
        idempotency_key=key,
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
    )
    recovery_db.add(existing)
    recovery_db.commit()
    recovered = _recover_intent_after_duplicate(recovery_db, invoice_id=13, idempotency_key=key)
    assert recovered.id == existing.id


def test_both_lookups_return_different_records_raises_mismatch(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = invoice_whatsapp_idempotency_key(14)
    row_invoice = InvoiceWhatsappDeliveryIntent(
        id=1001,
        organization_id=UUID(_ORG),
        invoice_id=14,
        member_id=1,
        idempotency_key=key,
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
    )
    row_key = InvoiceWhatsappDeliveryIntent(
        id=1002,
        organization_id=UUID(_ORG),
        invoice_id=14,
        member_id=1,
        idempotency_key=key,
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
    )
    monkeypatch.setattr(intent_service, "_existing_intent_for_invoice", lambda _s, _i: row_invoice)
    monkeypatch.setattr(
        intent_service,
        "_existing_intent_for_idempotency_key",
        lambda _s, _k: row_key,
    )
    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        _recover_intent_after_duplicate(recovery_db, invoice_id=14, idempotency_key=key)


def test_only_invoice_lookup_returns_matching_record(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = invoice_whatsapp_idempotency_key(15)
    row = InvoiceWhatsappDeliveryIntent(
        id=2001,
        organization_id=UUID(_ORG),
        invoice_id=15,
        member_id=1,
        idempotency_key=key,
        state="sent",
        dispatch_date_ist=date.today(),
        retry_count=1,
    )
    monkeypatch.setattr(intent_service, "_existing_intent_for_invoice", lambda _s, _i: row)
    monkeypatch.setattr(intent_service, "_existing_intent_for_idempotency_key", lambda _s, _k: None)
    recovered = _recover_intent_after_duplicate(recovery_db, invoice_id=15, idempotency_key=key)
    assert recovered.id == 2001
    assert recovered.retry_count == 1


def test_only_idempotency_lookup_returns_matching_record(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = invoice_whatsapp_idempotency_key(16)
    row = InvoiceWhatsappDeliveryIntent(
        id=3001,
        organization_id=UUID(_ORG),
        invoice_id=16,
        member_id=1,
        idempotency_key=key,
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
    )
    monkeypatch.setattr(intent_service, "_existing_intent_for_invoice", lambda _s, _i: None)
    monkeypatch.setattr(intent_service, "_existing_intent_for_idempotency_key", lambda _s, _k: row)
    recovered = _recover_intent_after_duplicate(recovery_db, invoice_id=16, idempotency_key=key)
    assert recovered.id == 3001


def test_association_mismatch_after_recognised_violation_fails(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=12)
    key = invoice_whatsapp_idempotency_key(12)
    wrong_key_row = InvoiceWhatsappDeliveryIntent(
        organization_id=UUID(_ORG),
        invoice_id=12,
        member_id=1,
        idempotency_key="vyon:invoice:other",
        state=INTENT_STATE_PENDING,
        dispatch_date_ist=date.today(),
    )
    recovery_db.add(wrong_key_row)
    recovery_db.commit()
    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        _recover_intent_after_duplicate(recovery_db, invoice_id=12, idempotency_key=key)


def test_unrelated_fk_violation_fails_staging(recovery_db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _invoice_row(recovery_db, invoice_id=30)
    real_flush = recovery_db.flush

    def fk_flush(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("FOREIGN KEY constraint failed: invoice_id"))

    recovery_db.flush = fk_flush  # type: ignore[method-assign]
    with pytest.raises(InvoiceWhatsappIntentError, match="persist_failed"):
        stage_invoice_whatsapp_delivery_intent(
            recovery_db,
            invoice_id=30,
            member_id=1,
            subscription_id=1,
            send_invoice_on_whatsapp=True,
        )
    recovery_db.flush = real_flush  # type: ignore[method-assign]


def test_unrelated_unique_violation_fails_staging(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=31)
    real_flush = recovery_db.flush

    def other_unique_flush(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("unique constraint members_mobile_number"))

    recovery_db.flush = other_unique_flush  # type: ignore[method-assign]
    with pytest.raises(InvoiceWhatsappIntentError, match="persist_failed"):
        stage_invoice_whatsapp_delivery_intent(
            recovery_db,
            invoice_id=31,
            member_id=1,
            subscription_id=1,
            send_invoice_on_whatsapp=True,
        )
    recovery_db.flush = real_flush  # type: ignore[method-assign]


def test_recognised_violation_without_matching_row_fails(recovery_db: Session) -> None:
    _invoice_row(recovery_db, invoice_id=32)
    key = invoice_whatsapp_idempotency_key(32)
    with pytest.raises(InvoiceWhatsappIntentError, match="persist_failed"):
        _recover_intent_after_duplicate(recovery_db, invoice_id=32, idempotency_key=key)


def test_stage_recovers_after_invoice_unique_violation_on_insert(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Insert path: flush hits uq_invoice_whatsapp_intents_invoice → stage returns committed row."""
    invoice_id = 40
    existing = _seed_committed_intent(
        recovery_db,
        invoice_id=invoice_id,
        state="processing",
        retry_count=7,
    )
    key = invoice_whatsapp_idempotency_key(invoice_id)
    _simulate_concurrent_insert_race(
        recovery_db,
        monkeypatch,
        duplicate_constraint_token=UQ_INVOICE_WHATSAPP_INTENTS_INVOICE,
    )

    result = stage_invoice_whatsapp_delivery_intent(
        recovery_db,
        invoice_id=invoice_id,
        member_id=1,
        subscription_id=1,
        send_invoice_on_whatsapp=True,
    )

    assert result is not None
    assert result.id == existing.id
    assert result.invoice_id == invoice_id
    assert result.idempotency_key == key
    assert result.state == "processing"
    assert result.retry_count == 7
    assert _intent_count(recovery_db) == 1


def test_stage_recovers_after_idempotency_unique_violation_on_insert(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Insert path: flush hits uq_invoice_whatsapp_intents_idempotency → stage returns committed row."""
    invoice_id = 41
    existing = _seed_committed_intent(
        recovery_db,
        invoice_id=invoice_id,
        state="sent",
        retry_count=4,
    )
    key = invoice_whatsapp_idempotency_key(invoice_id)
    _simulate_concurrent_insert_race(
        recovery_db,
        monkeypatch,
        duplicate_constraint_token=UQ_INVOICE_WHATSAPP_INTENTS_IDEMPOTENCY,
    )

    result = stage_invoice_whatsapp_delivery_intent(
        recovery_db,
        invoice_id=invoice_id,
        member_id=1,
        subscription_id=1,
        send_invoice_on_whatsapp=True,
    )

    assert result is not None
    assert result.id == existing.id
    assert result.idempotency_key == key
    assert result.state == "sent"
    assert result.retry_count == 4
    assert _intent_count(recovery_db) == 1


def test_stage_recovery_validates_association_after_recognised_duplicate(
    recovery_db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Insert duplicate recovery rejects committed row with wrong idempotency key."""
    invoice_id = 42
    _seed_committed_intent(
        recovery_db,
        invoice_id=invoice_id,
        idempotency_key="vyon:invoice:corrupt",
    )
    _simulate_concurrent_insert_race(
        recovery_db,
        monkeypatch,
        duplicate_constraint_token=UQ_INVOICE_WHATSAPP_INTENTS_INVOICE,
    )

    with pytest.raises(InvoiceWhatsappIntentError, match="association_mismatch"):
        stage_invoice_whatsapp_delivery_intent(
            recovery_db,
            invoice_id=invoice_id,
            member_id=1,
            subscription_id=1,
            send_invoice_on_whatsapp=True,
        )
    assert _intent_count(recovery_db) == 1