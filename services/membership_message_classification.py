"""Welcome vs renewal classification from Vyon subscription history (W2)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.membership_subscription import MembershipSubscription

WELCOME = "welcome"
RENEWAL = "renewal"


class MembershipMessageClassificationError(ValueError):
    """Raised when subscription history cannot be evaluated safely."""


def classify_membership_message_class(
    session: Session,
    *,
    member_id: int,
    subscription_id: int,
) -> str:
    """Count prior subscriptions for the member excluding the current subscription row."""
    try:
        prior_count = session.execute(
            select(func.count())
            .select_from(MembershipSubscription)
            .where(
                MembershipSubscription.member_id == member_id,
                MembershipSubscription.id != subscription_id,
            )
        ).scalar_one()
    except Exception as exc:  # noqa: BLE001
        raise MembershipMessageClassificationError("membership_classification_failed") from exc

    if int(prior_count) == 0:
        return WELCOME
    return RENEWAL