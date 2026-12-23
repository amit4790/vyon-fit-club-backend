"""
Optional PostgreSQL integration: concurrent intent staging.

Requires ``TEST_DATABASE_URL`` (main pytest Postgres — see docs/w2-testing-notes.md).
Not run in agent/CI by default; never uses ``DATABASE_URL`` as fallback.
"""

from __future__ import annotations

import threading
import uuid
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from core.config import settings
from models import Invoice, InvoiceWhatsappDeliveryIntent, Member, MembershipPlan, MembershipSubscription
from services.invoice_whatsapp_intent_service import stage_invoice_whatsapp_delivery_intent
from tests.pytest_postgres_url import require_integration_postgres_url

_ORG = "aaaaaaaa-bbbb-4ccc-dddd-eeeeeeeeeeee"
_INTENT_TABLE = InvoiceWhatsappDeliveryIntent.__table__


@pytest.fixture(scope="module")
def postgres_engine():
    url = require_integration_postgres_url()
    engine = create_engine(url, pool_pre_ping=True)
    with engine.connect() as conn:
        if not inspect(conn).has_table(_INTENT_TABLE.name):
            pytest.skip(
                "invoice_whatsapp_delivery_intents missing on TEST_DATABASE_URL "
                "(apply GMS migration r1s2t3u4v5w6 to the test database)"
            )
    yield engine
    engine.dispose()


def _cleanup_test_artifacts(
    factory: sessionmaker,
    *,
    invoice_id: int,
    subscription_id: int,
    member_id: int,
    plan_id: int,
) -> None:
    """Remove only rows created by this test (scoped IDs). Raises on cleanup failure."""
    cleanup: Session = factory()
    try:
        intents = cleanup.execute(
            select(InvoiceWhatsappDeliveryIntent).where(
                InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id
            )
        ).scalars().all()
        for intent in intents:
            cleanup.delete(intent)
        inv = cleanup.get(Invoice, invoice_id)
        if inv is not None:
            cleanup.delete(inv)
        sub_row = cleanup.get(MembershipSubscription, subscription_id)
        if sub_row is not None:
            cleanup.delete(sub_row)
        mem = cleanup.get(Member, member_id)
        if mem is not None:
            cleanup.delete(mem)
        plan = cleanup.get(MembershipPlan, plan_id)
        if plan is not None:
            cleanup.delete(plan)
        cleanup.commit()
    except Exception:
        cleanup.rollback()
        raise
    finally:
        cleanup.close()


def test_concurrent_duplicate_staging_postgres_two_sessions(
    postgres_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two DB connections race to stage the same invoice; expect one row and two successful returns."""
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG)

    mobile_suffix = uuid.uuid4().hex[:8]
    mobile_number = f"93{mobile_suffix}"[:10].ljust(10, "0")

    invoice_id = 0
    member_id = 0
    sub_id = 0
    plan_id = 0
    factory = sessionmaker(bind=postgres_engine, expire_on_commit=False)

    setup = factory()
    try:
        plan = MembershipPlan(
            name=f"PG-{mobile_suffix}",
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
        member = Member(
            full_name="PG Concurrent Intent",
            mobile_number=mobile_number,
            joined_at=date.today(),
            status="active",
        )
        setup.add_all([plan, member])
        setup.flush()
        plan_id = plan.id
        member_id = member.id
        sub = MembershipSubscription(
            member_id=member.id,
            plan_id=plan.id,
            start_date=date.today(),
            end_date=date.today(),
            base_price=100,
            tax_percent=5,
            tax_amount=5,
            total_amount=105,
        )
        setup.add(sub)
        setup.flush()
        sub_id = sub.id
        invoice = Invoice(
            member_id=member.id,
            subscription_id=sub.id,
            amount=105,
            status="pending",
        )
        setup.add(invoice)
        setup.commit()
        invoice_id = invoice.id
    finally:
        setup.close()

    barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[Exception] = []

    def worker() -> None:
        session = factory()
        try:
            barrier.wait(timeout=30)
            row = stage_invoice_whatsapp_delivery_intent(
                session,
                invoice_id=invoice_id,
                member_id=member_id,
                subscription_id=sub_id,
                send_invoice_on_whatsapp=True,
            )
            session.commit()
            assert row is not None
            results.append(row.id)
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            errors.append(exc)
        finally:
            session.close()

    t1 = threading.Thread(target=worker, name="intent-worker-1")
    t2 = threading.Thread(target=worker, name="intent-worker-2")
    try:
        t1.start()
        t2.start()
        t1.join(timeout=60)
        t2.join(timeout=60)
        if t1.is_alive() or t2.is_alive():
            pytest.fail("worker thread(s) did not finish within 60s")

        assert len(errors) == 0, f"worker errors: {errors!r}"
        assert len(results) == 2
        assert results[0] == results[1]

        verify = factory()
        try:
            count_for_invoice = verify.execute(
                select(func.count())
                .select_from(InvoiceWhatsappDeliveryIntent)
                .where(InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id)
            ).scalar_one()
            assert count_for_invoice == 1
            row = verify.execute(
                select(InvoiceWhatsappDeliveryIntent).where(
                    InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id
                )
            ).scalar_one()
            assert row.organization_id == UUID(_ORG)
        finally:
            verify.close()
    finally:
        _cleanup_test_artifacts(
            factory,
            invoice_id=invoice_id,
            subscription_id=sub_id,
            member_id=member_id,
            plan_id=plan_id,
        )