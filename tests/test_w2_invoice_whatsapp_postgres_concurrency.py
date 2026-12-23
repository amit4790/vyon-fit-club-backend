"""
Optional PostgreSQL integration: concurrent intent staging.

Requires ``TEST_DATABASE_URL`` (main pytest Postgres — see docs/w2-testing-notes.md).
Not run in agent/CI by default; never uses ``DATABASE_URL`` as fallback.
"""

from __future__ import annotations

import threading
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import sessionmaker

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


def test_concurrent_duplicate_staging_postgres_two_sessions(
    postgres_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two DB connections race to stage the same invoice; expect one row and two successful returns."""
    monkeypatch.setattr(settings, "gms_vyon_organization_id", _ORG)

    setup = sessionmaker(bind=postgres_engine)()
    try:
        plan = MembershipPlan(
            name="PG",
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
            mobile_number="9393939394",
            joined_at=date.today(),
            status="active",
        )
        setup.add_all([plan, member])
        setup.flush()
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
        invoice = Invoice(
            member_id=member.id,
            subscription_id=sub.id,
            amount=105,
            status="pending",
        )
        setup.add(invoice)
        setup.commit()
        invoice_id = invoice.id
        member_id = member.id
        sub_id = sub.id
    finally:
        setup.close()

    factory = sessionmaker(bind=postgres_engine, expire_on_commit=False)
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

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)

    verify = factory()
    try:
        count = verify.execute(select(func.count()).select_from(InvoiceWhatsappDeliveryIntent)).scalar_one()
        assert count == 1
        assert len(errors) == 0
        assert len(results) == 2
        assert results[0] == results[1]
        row = verify.execute(
            select(InvoiceWhatsappDeliveryIntent).where(
                InvoiceWhatsappDeliveryIntent.invoice_id == invoice_id
            )
        ).scalar_one()
        assert row.organization_id == UUID(_ORG)
    finally:
        verify.close()
        cleanup = factory()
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
            sub_row = cleanup.get(MembershipSubscription, sub_id)
            if sub_row is not None:
                cleanup.delete(sub_row)
            mem = cleanup.get(Member, member_id)
            if mem is not None:
                cleanup.delete(mem)
            cleanup.commit()
        except Exception:
            cleanup.rollback()
        finally:
            cleanup.close()