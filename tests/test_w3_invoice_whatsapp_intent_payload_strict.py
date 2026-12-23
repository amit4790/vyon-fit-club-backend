"""Strict JSON integer payload validation (parity with GMS)."""

from __future__ import annotations

import pytest

from business_outbox.invoice_whatsapp_intent_payload import (
    InvoiceWhatsappIntentPayloadError,
    validate_invoice_whatsapp_intent_payload,
)


def _base_payload(**overrides):
    base = {
        "schema_version": 1,
        "intent_id": 1,
        "invoice_id": 2,
        "subscription_id": 3,
        "idempotency_key": "vyon:invoice:2",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("intent_id", [True, False, 1.5, "1", "001", None])
def test_intent_id_strict_json_types_rejected(intent_id) -> None:
    with pytest.raises(InvoiceWhatsappIntentPayloadError, match="intent_id"):
        validate_invoice_whatsapp_intent_payload(_base_payload(intent_id=intent_id))


def test_intent_id_valid_positive_integer() -> None:
    payload = validate_invoice_whatsapp_intent_payload(_base_payload(intent_id=42))
    assert payload["intent_id"] == 42