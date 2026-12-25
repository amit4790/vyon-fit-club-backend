"""Stage membership welcome outbox when assignment is genuinely first-ever."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from services.invoice_whatsapp_intent_service import resolve_trusted_organization_id
from services.membership_message_classification import (
    WELCOME,
    MembershipMessageClassificationError,
    classify_membership_message_class,
)
from services.membership_welcome_outbox_service import stage_membership_welcome_outbox_event


class MembershipWelcomeStagingError(Exception):
    """Welcome staging failed; assignment transaction must roll back."""


class MembershipWelcomeStagingConfigurationError(Exception):
    """Trusted organisation UUID missing when welcome staging was required."""


def stage_membership_welcome_on_assignment_if_first_ever(
    session: Session,
    *,
    member_id: int,
    subscription_id: int,
) -> UUID | None:
    """
    Classify membership history and stage at most one welcome outbox event per subscription.

    Returns the staged event_id when welcome applies, else None.
    """
    try:
        message_class = classify_membership_message_class(
            session,
            member_id=member_id,
            subscription_id=subscription_id,
        )
    except MembershipMessageClassificationError as exc:
        raise MembershipWelcomeStagingError(str(exc)) from exc

    if message_class != WELCOME:
        return None

    try:
        organization_id = resolve_trusted_organization_id()
    except Exception as exc:  # noqa: BLE001 — configuration errors from invoice intent helper
        raise MembershipWelcomeStagingConfigurationError(str(exc)) from exc

    return stage_membership_welcome_outbox_event(
        session,
        organization_id=organization_id,
        member_id=member_id,
        subscription_id=subscription_id,
    )