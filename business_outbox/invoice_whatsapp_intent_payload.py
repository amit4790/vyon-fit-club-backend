"""Versioned payload for ``invoice.whatsapp_intent.staged`` (no PII in logs)."""

from __future__ import annotations

import re
from typing import Any

PAYLOAD_SCHEMA_VERSION_V1 = 1
PAYLOAD_SCHEMA_VERSION_V2 = 2
PAYLOAD_SCHEMA_VERSION_CURRENT = PAYLOAD_SCHEMA_VERSION_V2

REQUIRED_FIELDS_V1 = frozenset(
    {"schema_version", "intent_id", "invoice_id", "subscription_id", "idempotency_key"}
)
REQUIRED_FIELDS_V2 = REQUIRED_FIELDS_V1 | frozenset(
    {
        "member_id",
        "phone_e164",
        "invoice_whatsapp_opt_in",
        "utility_consent_idempotency_key",
    }
)
ALLOWED_MESSAGE_CLASSES = frozenset({"welcome", "renewal"})
_IDEMPOTENCY_RE = re.compile(r"^vyon:invoice:\d+$")
_UTILITY_CONSENT_KEY_RE = re.compile(r"^vyon:invoice:\d+:utility_opt_in$")
_E164_RE = re.compile(r"^\+[1-9]\d{1,14}$")


class InvoiceWhatsappIntentPayloadError(ValueError):
    pass


def _strict_json_int(field: str, raw: Any) -> int:
    if raw is None or isinstance(raw, bool) or isinstance(raw, float) or isinstance(raw, str):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    if not isinstance(raw, int):
        raise InvoiceWhatsappIntentPayloadError(f"{field}_invalid")
    return raw


def _positive_int(field: str, raw: Any) -> int:
    value = _strict_json_int(field, raw)
    if value <= 0:
        raise InvoiceWhatsappIntentPayloadError(f"{field}_must_be_positive")
    return value


def utility_consent_idempotency_key_for_invoice(invoice_id: int) -> str:
    return f"vyon:invoice:{invoice_id}:utility_opt_in"


def build_invoice_whatsapp_intent_payload(
    *,
    intent_id: int,
    invoice_id: int,
    subscription_id: int,
    member_id: int,
    phone_e164: str,
    idempotency_key: str,
    membership_message_class: str | None,
    invoice_whatsapp_opt_in: bool = True,
) -> dict[str, Any]:
    if not invoice_whatsapp_opt_in:
        raise InvoiceWhatsappIntentPayloadError("invoice_whatsapp_opt_in_required_for_staged_intent")
    key = (idempotency_key or "").strip()
    phone = (phone_e164 or "").strip()
    if not key:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_required")
    if not _E164_RE.match(phone):
        raise InvoiceWhatsappIntentPayloadError("phone_e164_invalid")
    payload = {
        "schema_version": PAYLOAD_SCHEMA_VERSION_CURRENT,
        "intent_id": intent_id,
        "invoice_id": invoice_id,
        "subscription_id": subscription_id,
        "member_id": member_id,
        "phone_e164": phone,
        "idempotency_key": key,
        "utility_consent_idempotency_key": utility_consent_idempotency_key_for_invoice(invoice_id),
        "invoice_whatsapp_opt_in": True,
        "membership_message_class": membership_message_class,
        "consent_provenance": "vyon_payment_capture_checkbox",
    }
    validate_invoice_whatsapp_intent_payload(payload)
    return payload


def validate_invoice_whatsapp_intent_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None or not isinstance(payload, dict):
        raise InvoiceWhatsappIntentPayloadError("payload_required")

    version = _strict_json_int("schema_version", payload.get("schema_version"))
    if version not in (PAYLOAD_SCHEMA_VERSION_V1, PAYLOAD_SCHEMA_VERSION_V2):
        raise InvoiceWhatsappIntentPayloadError("unsupported_payload_schema_version")

    required = REQUIRED_FIELDS_V1 if version == PAYLOAD_SCHEMA_VERSION_V1 else REQUIRED_FIELDS_V2
    missing = required - set(payload.keys())
    if missing:
        raise InvoiceWhatsappIntentPayloadError(f"payload_missing_fields:{','.join(sorted(missing))}")

    intent_id = _positive_int("intent_id", payload["intent_id"])
    invoice_id = _positive_int("invoice_id", payload["invoice_id"])
    subscription_id = _positive_int("subscription_id", payload["subscription_id"])

    try:
        key = str(payload["idempotency_key"]).strip()
    except (TypeError, ValueError) as exc:
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_invalid") from exc
    if not key or not _IDEMPOTENCY_RE.match(key):
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_format_invalid")
    if key != f"vyon:invoice:{invoice_id}":
        raise InvoiceWhatsappIntentPayloadError("idempotency_key_invoice_mismatch")

    message_class = payload.get("membership_message_class")
    if message_class is not None:
        normalized = str(message_class)
        if normalized not in ALLOWED_MESSAGE_CLASSES:
            raise InvoiceWhatsappIntentPayloadError("membership_message_class_invalid")

    result: dict[str, Any] = {
        "schema_version": version,
        "intent_id": intent_id,
        "invoice_id": invoice_id,
        "subscription_id": subscription_id,
        "idempotency_key": key,
        "membership_message_class": message_class,
    }

    if version == PAYLOAD_SCHEMA_VERSION_V2:
        member_id = _positive_int("member_id", payload["member_id"])
        if payload.get("invoice_whatsapp_opt_in") is not True:
            raise InvoiceWhatsappIntentPayloadError("invoice_whatsapp_opt_in_required")
        try:
            phone = str(payload["phone_e164"]).strip()
        except (TypeError, ValueError) as exc:
            raise InvoiceWhatsappIntentPayloadError("phone_e164_invalid") from exc
        if not _E164_RE.match(phone):
            raise InvoiceWhatsappIntentPayloadError("phone_e164_invalid")
        try:
            consent_key = str(payload["utility_consent_idempotency_key"]).strip()
        except (TypeError, ValueError) as exc:
            raise InvoiceWhatsappIntentPayloadError("utility_consent_idempotency_key_invalid") from exc
        expected_consent = utility_consent_idempotency_key_for_invoice(invoice_id)
        if consent_key != expected_consent:
            raise InvoiceWhatsappIntentPayloadError("utility_consent_idempotency_key_mismatch")
        provenance = payload.get("consent_provenance")
        if provenance is not None and str(provenance) != "vyon_payment_capture_checkbox":
            raise InvoiceWhatsappIntentPayloadError("consent_provenance_invalid")
        result.update(
            {
                "member_id": member_id,
                "phone_e164": phone,
                "invoice_whatsapp_opt_in": True,
                "utility_consent_idempotency_key": consent_key,
                "consent_provenance": "vyon_payment_capture_checkbox",
            }
        )

    return result