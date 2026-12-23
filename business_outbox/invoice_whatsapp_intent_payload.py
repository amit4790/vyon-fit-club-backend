"""Versioned payload for ``invoice.whatsapp_intent.staged`` (no PII)."""

from __future__ import annotations

import re
from typing import Any

PAYLOAD_SCHEMA_VERSION = 1
REQUIRED_FIELDS = frozenset(
    {"schema_version", "intent_id", "invoice_id", "subscription_id", "idempotency_key"}
)
ALLOWED_MESSAGE_CLASSES = frozenset({"welcome", "renewal"})
_IDEMPOTENCY_RE = re.compile(r"^vyon:invoice:\d+$")


class InvoiceWhatsappIntentPayloadError(ValueError):
    pass


def _strict_json_int(field: str, raw: Any) -> int:
    """Accept only JSON-style integers (Python ``int``, not bool/float/str)."""
    if raw is None:
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    if isinstance(raw, bool):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    if isinstance(raw, float):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    if isinstance(raw, str):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    if not isinstance(raw, int):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    return raw


def _positive_int(field: str, raw: Any) -> int:
    value = _strict_json_int(field, raw)
    if value <= 0:
        raise InvoiceWhatsappIntentPayloadError(f"{field}_must_be_positive")
    return value


def _schema_version(raw: Any) -> int:
    version = _strict_json_int("schema_version", raw)
    if version != PAYLOAD_SCHEMA_VERSION:
        raise InvoiceWhatsappIntentPayloadError("unsupported_payload_schema_version")
    return version


def build_invoice_whatsapp_intent_payload(
    *,
    intent_id: int,
    invoice_id: int,
    subscription_id: int,
    idempotency_key: str,
    membership_message_class: str | None,
) -> dict[str, Any]:
    key = (idempotency_key or "").strip()
    if not key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "intent_id": intent_id,
        "invoice_id": invoice_id,
        "subscription_id": subscription_id,
        "idempotency_key": key,
        "membership_message_class": membership_message_class,
    }
    validate_invoice_whatsapp_intent_payload(payload)
    return payload


def validate_invoice_whatsapp_intent_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None or not isinstance(payload, dict):
        raise InvoiceWhatsappIntentPayloadError("payload_required")
    missing = REQUIRED_FIELDS - set(payload.keys())
    if missing:
        raise InvoiceWhatsappIntentPayloadError(f"payload_missing_fields:{','.join(sorted(missing))}")

    _schema_version(payload["schema_version"])
    intent_id = _positive_int("intent_id", payload["intent_id"])
    invoice_id = _positive_int("invoice_id", payload["invoice_id"])
    subscription_id = _positive_int("subscription_id", payload["subscription_id"])

    try:
        key = str(payload["idempotency_key"]).strip()
    except (TypeError, ValueError) as exc:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_invalid") from exc
    if not key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    if not _IDEMPOTENCY_RE.match(key):
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_format_invalid")
    expected_key = f"vyon:invoice:{invoice_id}"
    if key != expected_key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_invoice_mismatch")

    message_class = payload.get("membership_message_class")
    if message_class is not None:
        try:
            normalized = str(message_class)
        except (TypeError, ValueError) as exc:
            raise InvoiceWhatsappIntentPayloadError("membership_message_class_invalid") from exc
        if normalized not in ALLOWED_MESSAGE_CLASSES:
            raise InvoiceWhatsappIntentPayloadError("membership_message_class_invalid")

    return {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "intent_id": intent_id,
        "invoice_id": invoice_id,
        "subscription_id": subscription_id,
        "idempotency_key": key,
        "membership_message_class": message_class,
    }