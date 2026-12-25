from __future__ import annotations

from enum import StrEnum


class BusinessEventType(StrEnum):
    INVOICE_WHATSAPP_INTENT_STAGED = "invoice.whatsapp_intent.staged"
    MEMBERSHIP_WELCOME_REQUESTED = "membership.welcome.requested"