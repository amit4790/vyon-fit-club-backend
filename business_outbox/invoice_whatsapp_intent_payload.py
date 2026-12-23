"""Versioned payload for ``invoice.whatsapp_intent.staged`` (no PII)."""

from __future__ import annotations

from typing import Any

PAYLOAD_SCHEMA_VERSION = 1
REQUIRED_FIELDS = frozenset(
    {"schema_version", "intent_id", "invoice_id", "subscription_id", "idempotency_key"}
)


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
    return {
        "schema_version": PAYLOAD_SCHEMA_VERSION,
        "intent_id": int(intent_id),
        "invoice_id": int(invoice_id),
        "subscription_id": int(subscription_id),
        "idempotency_key": key,
        "membership_message_class": membership_message_class,
    }


def validate_invoice_whatsapp_intent_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not payload or not isinstance(payload, dict):
        raise InvoiceWhatsappIntentPayloadError("payload_required")
    missing = REQUIRED_FIELDS - set(payload.keys())
    if missing:
        raise InvoiceWhatsappIntentPayloadError(f"payload_missing_fields:{','.join(sorted(missing))}")
    if int(payload["schema_version"]) != PAYLOAD_SCHEMA_VERSION:
        raise InvoiceWhatsappIntentPayloadError("unsupported_payload_schema_version")
    if not str(payload["idempotency_key"]).strip():
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    return payload