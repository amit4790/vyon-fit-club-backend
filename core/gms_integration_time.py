"""Calendar helpers for GMS Broadcast integration (isolated from gym admin date logic)."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

GMS_INTEGRATION_BUSINESS_TIMEZONE = ZoneInfo("Asia/Kolkata")


def gms_integration_business_today(*, moment: datetime | None = None) -> date:
    """
    Business "today" for eligibility reads consumed by Broadcast automation.

    Uses Asia/Kolkata explicitly (timezone-aware clock, not server-local ``date.today()``).
    """
    instant = moment or datetime.now(tz=GMS_INTEGRATION_BUSINESS_TIMEZONE)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=GMS_INTEGRATION_BUSINESS_TIMEZONE)
    return instant.astimezone(GMS_INTEGRATION_BUSINESS_TIMEZONE).date()