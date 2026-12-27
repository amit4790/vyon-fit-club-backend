"""Normalize member phone values to E.164 (parity with GMS ``broadcast/phone_e164``)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_E164_RE = re.compile(r"^\+[1-9]\d{1,14}$")
_IN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")


@dataclass(frozen=True, slots=True)
class PhoneNormalizeResult:
    value: str | None
    error: str | None

    @property
    def ok(self) -> bool:
        return self.value is not None and self.error is None


def normalize_phone_e164(raw: str) -> PhoneNormalizeResult:
    """Return E.164 or a row-level error message."""
    compact = re.sub(r"[\s\-.()]", "", (raw or "").strip())
    if not compact:
        return PhoneNormalizeResult(None, "Phone number is required")

    if compact.startswith("+"):
        if not _E164_RE.match(compact):
            return PhoneNormalizeResult(None, "Invalid international phone number")
        return PhoneNormalizeResult(compact, None)

    if compact.startswith("00"):
        candidate = "+" + compact[2:]
        if _E164_RE.match(candidate):
            return PhoneNormalizeResult(candidate, None)
        return PhoneNormalizeResult(None, "Invalid international phone number")

    digits = compact
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]

    if len(digits) == 12 and digits.startswith("91") and _IN_MOBILE_RE.match(digits[2:]):
        candidate = f"+{digits}"
        return PhoneNormalizeResult(candidate, None)

    if _IN_MOBILE_RE.match(digits):
        return PhoneNormalizeResult(f"+91{digits}", None)

    return PhoneNormalizeResult(None, "Invalid phone number; use E.164 or a valid 10-digit Indian mobile")