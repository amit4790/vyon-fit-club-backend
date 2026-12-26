"""Versioned payload for ``membership.welcome.requested`` (no PII)."""

from __future__ import annotations

import re
from typing import Any

PAYLOAD_SCHEMA_VERSION = 1
MEMBERSHIP_MESSAGE_CLASS_FIRST_EVER = "welcome"
REQUIRED_FIELDS = frozenset(
    {
        "schema_version",
        "subscription_id",
        "member_id",
        "membership_message_class",
        "idempotency_key",
    }
)
_IDEMPOTENCY_RE = re.compile(r"^vyon:membership-welcome:\d+$")


class MembershipWelcomePayloadError(ValueError):
    pass


def _strict_json_int(field: str, raw: Any) -> int:
    if raw is None or isinstance(raw, bool) or isinstance(raw, float) or isinstance(raw, str):
        raise MembershipWelcomePayloadError(f"{field}_invalid")
    if not isinstance(raw, int):
        raise MembershipWelcomePayloadError(f"{field}_invalid")
    return raw


def _positive_int(field: str, raw: Any) -> int:
    value = _strict_json_int(field, raw)
    if value <= 0:
        raise MembershipWelcomePayloadError(f"{field}_must_be_positive")
    return value


def membership_welcome_idempotency_key(subscription_id: int) -> str:
    return f"vyon:membership-welcome:{subscription_id}"


def build_membership_welcome_payload(
    *,
    subscription_id: int,
    member_id: int,
    idempotency_key: str,
    membership_message_class: str = MEMBERSHIP_MESSAGE_CLASS_FIRST_EVER,
    invoice_id: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "subscription_id": subscription_id,
        "member_id": member_id,
        "membership_message_class": membership_message_class,
        "idempotency_key": idempotency_key.strip(),
    }
    if invoice_id is not None:
        payload["invoice_id"] = invoice_id
    validate_membership_welcome_payload(payload)
    return payload


def validate_membership_welcome_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None or not isinstance(payload, dict):
        raise MembershipWelcomePayloadError("payload_required")
    missing = REQUIRED_FIELDS - set(payload.keys())
    if missing:
        raise MembershipWelcomePayloadError(f"payload_missing_fields:{','.join(sorted(missing))}")

    if _strict_json_int("schema_version", payload["schema_version"]) != PAYLOAD_SCHEMA_VERSION:
        raise MembershipWelcomePayloadError("unsupported_payload_schema_version")

    subscription_id = _positive_int("subscription_id", payload["subscription_id"])
    member_id = _positive_int("member_id", payload["member_id"])

    message_class = str(payload["membership_message_class"])
    if message_class != MEMBERSHIP_MESSAGE_CLASS_FIRST_EVER:
        raise MembershipWelcomePayloadError("membership_message_class_invalid")

    try:
        key = str(payload["idempotency_key"]).strip()
    except (TypeError, ValueError) as exc:
        raise MembershipWelcomePayloadError("idempotency_key_invalid") from exc
    if not key or not _IDEMPOTENCY_RE.match(key):
        raise MembershipWelcomePayloadError("idempotency_key_format_invalid")
    expected = membership_welcome_idempotency_key(subscription_id)
    if key != expected:
        raise MembershipWelcomePayloadError("idempotency_key_subscription_mismatch")

    result: dict[str, Any] = {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "subscription_id": subscription_id,
        "member_id": member_id,
        "membership_message_class": message_class,
        "idempotency_key": key,
    }
    if "invoice_id" in payload:
        result["invoice_id"] = _positive_int("invoice_id", payload["invoice_id"])
    return result