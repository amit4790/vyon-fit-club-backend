"""Membership lifecycle business calendar (Asia/Kolkata)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

MEMBERSHIP_BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")


def membership_business_today(*, moment: datetime | None = None) -> date:
    """
    Business "today" for membership expiry, activation, and device entitlement.

    Uses Asia/Kolkata explicitly (timezone-aware clock, not server-local ``date.today()``).
    """
    instant = moment or datetime.now(tz=MEMBERSHIP_BUSINESS_TIMEZONE)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=MEMBERSHIP_BUSINESS_TIMEZONE)
    return instant.astimezone(MEMBERSHIP_BUSINESS_TIMEZONE).date()