"""GMS cross-validation of welcome payload builder (not executed by agent)."""

from __future__ import annotations

from business_outbox.membership_welcome_payload import (
    MembershipWelcomePayloadError,
    build_membership_welcome_payload,
    validate_membership_welcome_payload,
)


def test_strict_integer_validation_rejects_bool() -> None:
    payload = build_membership_welcome_payload(
        subscription_id=1,
        member_id=2,
        idempotency_key="vyon:membership-welcome:1",
    )
    payload["member_id"] = True
    try:
        validate_membership_welcome_payload(payload)
        raise AssertionError("expected error")
    except MembershipWelcomePayloadError:
        pass