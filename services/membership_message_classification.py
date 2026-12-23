"""Welcome vs renewal classification from Vyon subscription history (W2)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.membership_lifecycle import STATUS_SCHEDULED
from models.membership_subscription import MembershipSubscription

WELCOME = "welcome"
RENEWAL = "renewal"


class MembershipMessageClassificationError(ValueError):
    """Raised when subscription history cannot be evaluated safely."""


def _ancestor_subscription_ids(rows: list[MembershipSubscription], current_id: int) -> set[int]:
    """Walk ``resume_after_subscription_id`` backwards from the current row."""
    by_id = {row.id: row for row in rows}
    current = by_id.get(current_id)
    if current is None:
        return set()

    ancestors: set[int] = set()
    walk = current.resume_after_subscription_id
    seen: set[int] = set()
    while walk is not None and walk not in seen:
        seen.add(walk)
        ancestors.add(walk)
        predecessor = by_id.get(walk)
        walk = predecessor.resume_after_subscription_id if predecessor else None
    return ancestors


def _is_queued_successor_of(
    rows: list[MembershipSubscription],
    *,
    current_id: int,
    candidate_id: int,
) -> bool:
    """True when ``candidate`` waits on ``current`` via the lifecycle resume_after queue."""
    by_id = {row.id: row for row in rows}
    candidate = by_id.get(candidate_id)
    if candidate is None:
        return False

    walk = candidate.resume_after_subscription_id
    seen: set[int] = set()
    while walk is not None:
        if walk == current_id:
            return True
        if walk in seen:
            return False
        seen.add(walk)
        predecessor = by_id.get(walk)
        walk = predecessor.resume_after_subscription_id if predecessor else None
    return False


def _is_future_scheduled_renewal_not_prior(
    row: MembershipSubscription,
    current: MembershipSubscription,
) -> bool:
    """
    Orphan/unlinked scheduled rows with start on/after the current term are future stack
    purchases — they must not make the current first membership look like a renewal.
    """
    if row.status != STATUS_SCHEDULED:
        return False
    if row.resume_after_subscription_id is not None:
        return False
    return row.start_date >= current.start_date


def _preceding_subscription_ids(rows: list[MembershipSubscription], current_id: int) -> set[int]:
    """
    Subscriptions that belong to membership history **before** the current term.

    Ordering follows lifecycle queue semantics (``resume_after_subscription_id``), not
    ``start_date`` alone: stacked scheduled renewals wait on their anchor and are excluded
    from the current term's prior count; unlinked future scheduled rows are excluded too.
    """
    by_id = {row.id: row for row in rows}
    current = by_id.get(current_id)
    if current is None:
        return set()

    preceding = _ancestor_subscription_ids(rows, current_id)
    for row in rows:
        if row.id == current_id or row.id in preceding:
            continue
        if _is_queued_successor_of(rows, current_id=current_id, candidate_id=row.id):
            continue
        if _is_future_scheduled_renewal_not_prior(row, current):
            continue
        preceding.add(row.id)
    return preceding


def classify_membership_message_class(
    session: Session,
    *,
    member_id: int,
    subscription_id: int,
) -> str:
    """Classify welcome vs renewal from genuinely preceding subscriptions only."""
    try:
        rows = list(
            session.execute(
                select(MembershipSubscription).where(MembershipSubscription.member_id == member_id)
            ).scalars()
        )
    except Exception as exc:  # noqa: BLE001
        raise MembershipMessageClassificationError("membership_classification_failed") from exc

    current = next((row for row in rows if row.id == subscription_id), None)
    if current is None or current.member_id != member_id:
        raise MembershipMessageClassificationError("membership_classification_failed")

    if not _preceding_subscription_ids(rows, subscription_id):
        return WELCOME
    return RENEWAL