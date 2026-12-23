"""Deprecated: use ``core.push_device_registration`` for per-serial evidence."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models import Member

_MEMBER_PUSH_USER_LIFECYCLE_STATUSES = frozenset({"mapped", "pending", "synced", "failed"})


def member_has_push_user_on_devices(member: Member) -> bool:
    """Legacy helper — do not use for Grp command eligibility (see ``push_device_registration``)."""
    return member.device_sync_status in _MEMBER_PUSH_USER_LIFECYCLE_STATUSES