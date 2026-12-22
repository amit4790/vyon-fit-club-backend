"""Regression tests for membership invoice pricing and renewal snapshots."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from core.membership_lifecycle import ASSIGNMENT_INTENT_NEW, ASSIGNMENT_INTENT_RENEW
from models import Invoice, Member, MembershipPlan, MembershipSubscription
from schemas.invoice import CapturePaymentRequest
from services.invoice_service import InvoiceService
from services.subscription_service import SubscriptionService


@pytest.fixture(autouse=True)
def _stub_subscription_side_effects(monkeypatch):
    monkeypatch.setattr(
        SubscriptionService,
        "_sync_device_access_for_members",
        lambda self, member_ids: None,
    )
    monkeypatch.setattr(SubscriptionService, "sync_expired_subscriptions", lambda self: None)


def _seed_catalogue_plan(db: Session, *, total_price: float = 18000.0) -> MembershipPlan:
    base = round(total_price / 1.05, 2)
    tax = round(total_price - base, 2)
    plan = MembershipPlan(
        name=f"Plan {int(total_price)}",
        family_name="VYON TEST",
        variant_name=None,
        duration_months=12,
        duration_label="12 Months",
        duration_days=365,
        base_price=base,
        tax_percent=5,
        total_price=total_price,
        price=total_price,
        is_active=True,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def _seed_member(db: Session, mobile: str) -> Member:
    member = Member(
        full_name=f"Member {mobile}",
        mobile_number=mobile,
        joined_at=date.today(),
        status="active",
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def test_assign_subscription_sets_invoice_original_price(db: Session):
    plan = _seed_catalogue_plan(db)
    member = _seed_member(db, "9300000001")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    assert invoice.original_price is not None
    assert float(invoice.original_price) == pytest.approx(float(sub.total_amount), rel=0, abs=0.01)
    assert invoice.final_amount_received is None


def test_capture_payment_persists_negotiated_discount(db: Session):
    plan = _seed_catalogue_plan(db, total_price=18000.0)
    member = _seed_member(db, "9300000002")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    captured = InvoiceService(db).capture_payment_for_subscription(
        subscription_id=sub.id,
        payload=CapturePaymentRequest(
            original_price=18000.0,
            final_amount_received=12000.0,
            amount_paid_today=12000.0,
            payment_mode="cash",
        ),
    )
    assert captured.final_amount_received == pytest.approx(12000.0)
    assert captured.original_price == pytest.approx(18000.0)
    assert captured.discount_amount == pytest.approx(6000.0)
    assert captured.outstanding_balance == pytest.approx(0.0)
    assert captured.status == "paid"


def test_change_plan_preserves_paid_negotiated_invoice(db: Session):
    plan = _seed_catalogue_plan(db, total_price=18000.0)
    member = _seed_member(db, "9300000003")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    InvoiceService(db).capture_payment_for_subscription(
        subscription_id=sub.id,
        payload=CapturePaymentRequest(
            original_price=18000.0,
            final_amount_received=12000.0,
            amount_paid_today=12000.0,
            payment_mode="cash",
        ),
    )
    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan.id,
        duration_value=14,
        duration_unit="months",
    )
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    assert invoice.status == "paid"
    assert float(invoice.final_amount_received or 0) == pytest.approx(12000.0)
    assert float(invoice.original_price or 0) == pytest.approx(18000.0)
    assert float(invoice.discount_amount or 0) == pytest.approx(6000.0)


def test_change_plan_preserves_agreed_final_on_pending_invoice(db: Session):
    plan = _seed_catalogue_plan(db, total_price=18000.0)
    member = _seed_member(db, "9300000004")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    invoice.original_price = 18000.0
    invoice.final_amount_received = 12000.0
    invoice.discount_amount = 6000.0
    invoice.discount_percentage = 33.33
    invoice.gst_amount = 571.43
    invoice.amount = 12000.0
    invoice.outstanding_balance = 12000.0
    db.commit()

    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan.id,
        duration_value=14,
        duration_unit="months",
    )
    db.refresh(invoice)
    assert float(invoice.original_price or 0) == pytest.approx(18000.0)
    assert float(invoice.final_amount_received or 0) == pytest.approx(12000.0)
    assert float(invoice.discount_amount or 0) == pytest.approx(6000.0)
    assert float(invoice.discount_percentage or 0) == pytest.approx(33.33, abs=0.01)
    assert float(invoice.gst_amount or 0) == pytest.approx(571.43, abs=0.01)
    assert invoice.status == "pending"


def test_change_plan_preserves_agreed_snapshot_when_catalogue_price_changes(db: Session):
    plan_a = _seed_catalogue_plan(db, total_price=18000.0)
    plan_b = _seed_catalogue_plan(db, total_price=21000.0)
    member = _seed_member(db, "9300000008")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan_a.id,
        start_date=date.today() - timedelta(days=400),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    row = db.query(MembershipSubscription).filter_by(id=sub.id).one()
    row.status = "expired"
    row.end_date = date.today() - timedelta(days=1)
    db.commit()

    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    invoice.original_price = 18000.0
    invoice.final_amount_received = 12000.0
    invoice.discount_amount = 6000.0
    invoice.discount_percentage = 33.33
    invoice.gst_amount = 571.43
    invoice.amount = 12000.0
    invoice.outstanding_balance = 12000.0
    db.commit()

    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan_b.id,
        duration_value=12,
        duration_unit="months",
    )
    db.refresh(invoice)
    assert float(invoice.original_price or 0) == pytest.approx(18000.0)
    assert float(invoice.final_amount_received or 0) == pytest.approx(12000.0)
    assert float(invoice.discount_amount or 0) == pytest.approx(6000.0)
    assert float(invoice.discount_percentage or 0) == pytest.approx(33.33, abs=0.01)
    assert float(invoice.gst_amount or 0) == pytest.approx(571.43, abs=0.01)
    assert float(invoice.outstanding_balance or 0) == pytest.approx(12000.0)


def test_change_plan_refreshes_catalogue_only_when_unnegotiated_pending(db: Session):
    plan_a = _seed_catalogue_plan(db, total_price=18000.0)
    plan_b = _seed_catalogue_plan(db, total_price=21000.0)
    member = _seed_member(db, "9300000005")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan_a.id,
        start_date=date.today() - timedelta(days=400),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    row = db.query(MembershipSubscription).filter_by(id=sub.id).one()
    row.status = "expired"
    row.end_date = date.today() - timedelta(days=1)
    db.commit()

    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan_b.id,
        duration_value=12,
        duration_unit="months",
    )
    row = db.query(MembershipSubscription).filter_by(id=sub.id).one()
    db.refresh(row)
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    assert invoice.final_amount_received is None
    assert float(invoice.original_price or 0) == pytest.approx(float(row.total_amount), rel=0, abs=0.01)
    assert float(invoice.amount) == pytest.approx(float(row.total_amount), rel=0, abs=0.01)


def _expire_subscription_for_plan_change(db: Session, sub_id: int) -> MembershipSubscription:
    row = db.query(MembershipSubscription).filter_by(id=sub_id).one()
    row.status = "expired"
    row.end_date = date.today() - timedelta(days=1)
    db.commit()
    return row


def _apply_legacy_partial_invoice_snapshot(invoice: Invoice, *, total_paid: float | None) -> dict[str, float | str]:
    snapshot = {
        "original_price": 18000.0,
        "final_amount_received": 12000.0,
        "discount_amount": 6000.0,
        "discount_percentage": 33.33,
        "gst_amount": 571.43,
        "amount": 12000.0,
        "outstanding_balance": 7000.0,
        "amount_paid_today": 5000.0,
        "status": "partial",
    }
    invoice.original_price = snapshot["original_price"]
    invoice.final_amount_received = snapshot["final_amount_received"]
    invoice.discount_amount = snapshot["discount_amount"]
    invoice.discount_percentage = snapshot["discount_percentage"]
    invoice.gst_amount = snapshot["gst_amount"]
    invoice.amount = snapshot["amount"]
    invoice.outstanding_balance = snapshot["outstanding_balance"]
    invoice.amount_paid_today = snapshot["amount_paid_today"]
    invoice.status = snapshot["status"]
    invoice.total_paid = total_paid
    return snapshot


@pytest.mark.parametrize(
    "legacy_total_paid",
    [0, None],
    ids=["total_paid_zero", "total_paid_null"],
)
def test_change_plan_preserves_legacy_partial_invoice_snapshot(db: Session, legacy_total_paid):
    plan_a = _seed_catalogue_plan(db, total_price=18000.0)
    plan_b = _seed_catalogue_plan(db, total_price=21000.0)
    member = _seed_member(db, "9300000009")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan_a.id,
        start_date=date.today() - timedelta(days=400),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    _expire_subscription_for_plan_change(db, sub.id)

    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    expected = _apply_legacy_partial_invoice_snapshot(invoice, total_paid=legacy_total_paid)
    db.commit()

    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan_b.id,
        duration_value=12,
        duration_unit="months",
    )
    db.refresh(invoice)
    assert invoice.status == expected["status"]
    assert float(invoice.original_price or 0) == pytest.approx(expected["original_price"])
    assert float(invoice.final_amount_received or 0) == pytest.approx(expected["final_amount_received"])
    assert float(invoice.discount_amount or 0) == pytest.approx(expected["discount_amount"])
    assert float(invoice.discount_percentage or 0) == pytest.approx(expected["discount_percentage"], abs=0.01)
    assert float(invoice.gst_amount or 0) == pytest.approx(expected["gst_amount"], abs=0.01)
    assert float(invoice.amount) == pytest.approx(expected["amount"])
    assert float(invoice.outstanding_balance or 0) == pytest.approx(expected["outstanding_balance"])
    assert float(invoice.amount_paid_today or 0) == pytest.approx(expected["amount_paid_today"])


def _apply_legacy_pending_with_amount_paid_snapshot(
    invoice: Invoice,
    *,
    total_paid: float | None,
) -> dict[str, float | str]:
    snapshot = {
        "original_price": 18000.0,
        "final_amount_received": 12000.0,
        "discount_amount": 6000.0,
        "discount_percentage": 33.33,
        "gst_amount": 571.43,
        "amount": 12000.0,
        "outstanding_balance": 7000.0,
        "amount_paid_today": 5000.0,
        "status": "pending",
    }
    invoice.original_price = snapshot["original_price"]
    invoice.final_amount_received = snapshot["final_amount_received"]
    invoice.discount_amount = snapshot["discount_amount"]
    invoice.discount_percentage = snapshot["discount_percentage"]
    invoice.gst_amount = snapshot["gst_amount"]
    invoice.amount = snapshot["amount"]
    invoice.outstanding_balance = snapshot["outstanding_balance"]
    invoice.amount_paid_today = snapshot["amount_paid_today"]
    invoice.status = snapshot["status"]
    invoice.total_paid = total_paid
    return snapshot


@pytest.mark.parametrize(
    "legacy_total_paid",
    [0, None],
    ids=["total_paid_zero", "total_paid_null"],
)
def test_change_plan_preserves_pending_legacy_amount_paid_today_snapshot(
    db: Session,
    legacy_total_paid,
):
    """Pending status with collections only in amount_paid_today (inconsistent legacy row)."""
    plan_a = _seed_catalogue_plan(db, total_price=18000.0)
    plan_b = _seed_catalogue_plan(db, total_price=21000.0)
    member = _seed_member(db, "9300000010")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan_a.id,
        start_date=date.today() - timedelta(days=400),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    _expire_subscription_for_plan_change(db, sub.id)

    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    expected = _apply_legacy_pending_with_amount_paid_snapshot(invoice, total_paid=legacy_total_paid)
    db.commit()

    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan_b.id,
        duration_value=12,
        duration_unit="months",
    )
    db.refresh(invoice)
    assert invoice.status == expected["status"]
    assert float(invoice.original_price or 0) == pytest.approx(expected["original_price"])
    assert float(invoice.final_amount_received or 0) == pytest.approx(expected["final_amount_received"])
    assert float(invoice.discount_amount or 0) == pytest.approx(expected["discount_amount"])
    assert float(invoice.discount_percentage or 0) == pytest.approx(expected["discount_percentage"], abs=0.01)
    assert float(invoice.gst_amount or 0) == pytest.approx(expected["gst_amount"], abs=0.01)
    assert float(invoice.amount) == pytest.approx(expected["amount"])
    assert float(invoice.outstanding_balance or 0) == pytest.approx(expected["outstanding_balance"])
    assert float(invoice.amount_paid_today or 0) == pytest.approx(expected["amount_paid_today"])


def _apply_legacy_pending_amount_paid_today_guard_snapshot(
    invoice: Invoice,
    *,
    total_paid: float | None,
) -> dict[str, float | str | None]:
    """Legacy row: no agreed final, but amount_paid_today records a prior collection."""
    snapshot: dict[str, float | str | None] = {
        "original_price": 18000.0,
        "final_amount_received": None,
        "discount_amount": 6000.0,
        "discount_percentage": 33.33,
        "gst_amount": 571.43,
        "amount": 12000.0,
        "outstanding_balance": 7000.0,
        "amount_paid_today": 5000.0,
        "status": "pending",
    }
    invoice.status = snapshot["status"]
    invoice.original_price = snapshot["original_price"]
    invoice.final_amount_received = snapshot["final_amount_received"]
    invoice.discount_amount = snapshot["discount_amount"]
    invoice.discount_percentage = snapshot["discount_percentage"]
    invoice.gst_amount = snapshot["gst_amount"]
    invoice.amount = snapshot["amount"]
    invoice.outstanding_balance = snapshot["outstanding_balance"]
    invoice.amount_paid_today = snapshot["amount_paid_today"]
    invoice.total_paid = total_paid
    return snapshot


@pytest.mark.parametrize(
    "legacy_total_paid",
    [0, None],
    ids=["total_paid_zero", "total_paid_null"],
)
def test_sync_pending_invoice_catalogue_placeholders_preserves_amount_paid_today_legacy_collections(
    db: Session,
    legacy_total_paid,
):
    """
    Exercises the amount_paid_today > 0 guard (final_amount_received unset so agreed-final does not run).
    """
    plan = _seed_catalogue_plan(db, total_price=18000.0)
    member = _seed_member(db, "9300000011")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    expected = _apply_legacy_pending_amount_paid_today_guard_snapshot(
        invoice,
        total_paid=legacy_total_paid,
    )
    db.commit()

    row = db.query(MembershipSubscription).filter_by(id=sub.id).one()
    SubscriptionService(db)._sync_pending_invoice_catalogue_placeholders(
        invoice,
        catalogue_total=Decimal("21000.00"),
        row=row,
    )
    db.refresh(invoice)

    assert invoice.status == expected["status"]
    assert float(invoice.original_price or 0) == pytest.approx(expected["original_price"])
    assert invoice.final_amount_received is None
    assert float(invoice.discount_amount or 0) == pytest.approx(expected["discount_amount"])
    assert float(invoice.discount_percentage or 0) == pytest.approx(expected["discount_percentage"], abs=0.01)
    assert float(invoice.gst_amount or 0) == pytest.approx(expected["gst_amount"], abs=0.01)
    assert float(invoice.amount) == pytest.approx(expected["amount"])
    assert float(invoice.outstanding_balance or 0) == pytest.approx(expected["outstanding_balance"])
    assert float(invoice.amount_paid_today or 0) == pytest.approx(expected["amount_paid_today"])
    if legacy_total_paid is None:
        assert invoice.total_paid is None
    else:
        assert float(invoice.total_paid or 0) == pytest.approx(0.0)


def test_change_plan_does_not_reset_partial_payment_snapshot(db: Session):
    plan = _seed_catalogue_plan(db, total_price=18000.0)
    member = _seed_member(db, "9300000007")
    sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=date.today(),
        assignment_intent=ASSIGNMENT_INTENT_NEW,
    )
    InvoiceService(db).capture_payment_for_subscription(
        subscription_id=sub.id,
        payload=CapturePaymentRequest(
            original_price=18000.0,
            final_amount_received=12000.0,
            amount_paid_today=5000.0,
            payment_mode="cash",
        ),
    )
    SubscriptionService(db).change_subscription_plan(
        subscription_id=sub.id,
        plan_id=plan.id,
        duration_value=14,
        duration_unit="months",
    )
    invoice = db.query(Invoice).filter_by(subscription_id=sub.id).one()
    assert invoice.status == "partial"
    assert float(invoice.final_amount_received or 0) == pytest.approx(12000.0)
    assert float(invoice.total_paid or 0) == pytest.approx(5000.0)
    assert float(invoice.outstanding_balance or 0) == pytest.approx(7000.0)


def test_renew_creates_independent_invoice_without_touching_prior(db: Session):
    plan = _seed_catalogue_plan(db)
    member = _seed_member(db, "9300000006")
    today = date.today()
    prior = MembershipSubscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=today - timedelta(days=300),
        end_date=today + timedelta(days=10),
        duration_value=12,
        duration_unit="months",
        base_price=float(plan.base_price),
        tax_percent=5,
        tax_amount=float(plan.total_price) - float(plan.base_price),
        total_amount=float(plan.total_price),
        payment_status="paid",
        status="active",
    )
    db.add(prior)
    db.commit()
    db.refresh(prior)
    prior_invoice = Invoice(
        member_id=member.id,
        subscription_id=prior.id,
        amount=12000.0,
        original_price=18000.0,
        final_amount_received=12000.0,
        discount_amount=6000.0,
        total_paid=12000.0,
        outstanding_balance=0.0,
        status="paid",
    )
    db.add(prior_invoice)
    db.commit()

    renew_sub, _ = SubscriptionService(db).assign_subscription(
        member_id=member.id,
        plan_id=plan.id,
        start_date=today + timedelta(days=11),
        assignment_intent=ASSIGNMENT_INTENT_RENEW,
    )
    assert renew_sub.id != prior.id
    renew_invoice = db.query(Invoice).filter_by(subscription_id=renew_sub.id).one()
    assert renew_invoice.id != prior_invoice.id
    db.refresh(prior_invoice)
    assert float(prior_invoice.final_amount_received or 0) == pytest.approx(12000.0)
    assert renew_invoice.final_amount_received is None
    assert float(renew_invoice.original_price or 0) == pytest.approx(float(renew_sub.total_amount), rel=0, abs=0.01)