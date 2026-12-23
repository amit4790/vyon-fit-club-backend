"""Member ↔ PUSH device user lifecycle helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from models import Member

# ``unlinked`` is the default / post-clear state; all other statuses mean the member
# has been mapped or has had USER/USERINFO queued or ACK'd on PUSH devices.
_MEMBER_PUSH_USER_LIFECYCLE_STATUSES = frozenset({"mapped", "pending", "synced", "failed"})


def member_has_push_user_on_devices(member: Member) -> bool:
    """True when Grp-only USERINFO updates are valid (user exists or is in sync pipeline)."""
    return member.device_sync_status in _MEMBER_PUSH_USER_LIFECYCLE_STATUSES