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


def build_invoice_whatsapp_intent_payload(
    *,
    intent_id: int,
    invoice_id: int,
    subscription_id: int,
    idempotency_key: str,
    membership_message_class: str | None,
) -> dict[str, Any]:
    key = idempotency_key.strip()
    if not key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "intent_id": int(intent_id),
        "invoice_id": int(invoice_id),
        "subscription_id": int(subscription_id),
        "idempotency_key": key,
        "membership_message_class": membership_message_class,
    }
    validate_invoice_whatsapp_intent_payload(payload)
    return payload


def validate_invoice_whatsapp_intent_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not payload or not isinstance(payload, dict):
        raise InvoiceWhatsappIntentPayloadError("payload_required")
    missing = REQUIRED_FIELDS - set(payload.keys())
    if missing:
        raise InvoiceWhatsappIntentPayloadError(f"payload_missing_fields:{','.join(sorted(missing))}")
    if int(payload["schema_version"]) != PAYLOAD_SCHEMA_VERSION:
        raise InvoiceWhatsappIntentPayloadError("unsupported_payload_schema_version")
    key = str(payload["idempotency_key"]).strip()
    if not key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    if not _IDEMPOTENCY_RE.match(key):
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_format_invalid")
    invoice_id = int(payload["invoice_id"])
    expected_key = f"vyon:invoice:{invoice_id}"
    if key != expected_key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_invoice_mismatch")
    message_class = payload.get("membership_message_class")
    if message_class is not None and str(message_class) not in ALLOWED_MESSAGE_CLASSES:
        raise InvoiceWhatsappIntentPayloadError("membership_message_class_invalid")
    return payload