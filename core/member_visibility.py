"""
Cash-paid member visibility policy (Vyon-only).

From 22 Dec 2026 (Asia/Kolkata), members created on/after that date whose initial
recorded membership payment is cash are visible only to SUPER_ADMIN.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Date, and_, cast, exists, func, or_, select, true
from sqlalchemy.orm import Session

from core.roles import UserRole
from models import Invoice, Member

IST = ZoneInfo("Asia/Kolkata")

# Business effective date: start of 22 Dec 2026 in Asia/Kolkata.
CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_IST = datetime(2026, 12, 22, 0, 0, 0, tzinfo=IST)
CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC = CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_IST.astimezone(
    timezone.utc
)

INITIAL_PAYMENT_MODE_CASH = "cash"


def _initial_recorded_payment_chronology():
    """Sort key: payment_date when captured; otherwise calendar date of issued_at."""
    return func.coalesce(Invoice.payment_date, cast(Invoice.issued_at, Date))


def _initial_recorded_payment_order_by():
    return (
        _initial_recorded_payment_chronology().asc(),
        Invoice.issued_at.asc(),
        Invoice.id.asc(),
    )


def is_unrestricted_viewer_role(role: str | None) -> bool:
    return role == UserRole.SUPER_ADMIN.value


def first_recorded_payment_mode_expression() -> ColumnElement:
    """
    Correlated scalar subquery: payment_mode of the earliest captured payment on the member.

    Recorded payment_mode is the first invoice (by payment_date, issued_at, id) with payment_mode set.
    """
    return (
        select(Invoice.payment_mode)
        .where(
            Invoice.member_id == Member.id,
            Invoice.payment_mode.isnot(None),
            Invoice.payment_mode != "",
        )
        .order_by(*_initial_recorded_payment_order_by())
        .limit(1)
        .correlate(Member)
        .scalar_subquery()
    )


def member_visible_to_viewer_clause() -> ColumnElement[bool]:
    """
    SQL filter: Member row is visible to non-super-admin viewers.

    Apply on queries that already constrain Member (deleted_at, etc.).
    """
    first_mode = first_recorded_payment_mode_expression()
    return or_(
        Member.created_at < CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC,
        first_mode.is_(None),
        first_mode != INITIAL_PAYMENT_MODE_CASH,
    )


def member_hidden_cash_paid_clause() -> ColumnElement[bool]:
    """Inverse of visibility — member matches cash-paid concealment policy."""
    first_mode = first_recorded_payment_mode_expression()
    return and_(
        Member.created_at >= CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC,
        first_mode == INITIAL_PAYMENT_MODE_CASH,
    )


def apply_member_visibility_to_statement(statement, role: str | None):
    """Add visibility predicate when statement selects from Member and role is restricted."""
    if role is None or is_unrestricted_viewer_role(role):
        return statement
    return statement.where(member_visible_to_viewer_clause())


def member_id_visible_exists(member_id_column, role: str | None) -> ColumnElement[bool]:
    """Exists subquery: member_id points to a member visible to the viewer role."""
    if role is None or is_unrestricted_viewer_role(role):
        return true()
    return exists(
        select(1).where(
            Member.id == member_id_column,
            Member.deleted_at.is_(None),
            member_visible_to_viewer_clause(),
        )
    )


def is_member_hidden_from_viewer(db: Session, member: Member, role: str | None) -> bool:
    """Python-side check for a loaded Member row (e.g. linked member login)."""
    if is_unrestricted_viewer_role(role):
        return False
    if member.created_at < CASH_PAID_MEMBER_VISIBILITY_EFFECTIVE_UTC:
        return False
    first_mode = (
        db.execute(
            select(Invoice.payment_mode)
            .where(
                Invoice.member_id == member.id,
                Invoice.payment_mode.isnot(None),
                Invoice.payment_mode != "",
            )
            .order_by(*_initial_recorded_payment_order_by())
            .limit(1)
        )
        .scalar_one_or_none()
    )
    if first_mode is None:
        return False
    return first_mode == INITIAL_PAYMENT_MODE_CASH