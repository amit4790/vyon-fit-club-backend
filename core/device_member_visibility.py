"""Filter biometric device rows that reference member PINs for role-based visibility."""

from __future__ import annotations

from sqlalchemy.orm import Session

from core.member_visibility import is_unrestricted_viewer_role
from repositories.member_repository import MemberRepository

# Trainer device PINs use 50000 + trainer_id; member PINs equal member id.
TRAINER_DEVICE_PIN_OFFSET = 50000


def parse_member_id_from_device_user_id(user_id: str | None) -> int | None:
    if not user_id:
        return None
    text = str(user_id).strip()
    if not text.isdigit():
        return None
    pin = int(text)
    if pin >= TRAINER_DEVICE_PIN_OFFSET:
        return None
    return pin


def visible_member_ids_for_device_users(
    db: Session,
    user_ids: list[str | None],
    role: str | None,
) -> set[int]:
    if role is None or is_unrestricted_viewer_role(role):
        return {mid for uid in user_ids if (mid := parse_member_id_from_device_user_id(uid)) is not None}
    member_ids = sorted(
        {mid for uid in user_ids if (mid := parse_member_id_from_device_user_id(uid)) is not None}
    )
    if not member_ids:
        return set()
    repo = MemberRepository(db, viewer_role=role)
    return {member.id for member in repo.list_members_by_ids(member_ids)}


def device_user_visible_to_viewer(
    db: Session,
    user_id: str | None,
    role: str | None,
    visible_member_ids: set[int] | None = None,
) -> bool:
    member_id = parse_member_id_from_device_user_id(user_id)
    if member_id is None:
        return True
    if role is None or is_unrestricted_viewer_role(role):
        return True
    if visible_member_ids is not None:
        return member_id in visible_member_ids
    return MemberRepository(db, viewer_role=role).get_member_by_id(member_id) is not None