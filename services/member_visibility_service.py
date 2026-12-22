"""Enforce member visibility policy for API-facing operations."""

from __future__ import annotations

from sqlalchemy.orm import Session

from core.roles import UserRole
from models import Member
from repositories.member_repository import MemberRepository
from services.member_service import MemberNotFoundError


class MemberVisibilityService:
    def __init__(self, db: Session, viewer_role: str | None):
        self.db = db
        self.viewer_role = viewer_role
        self._member_repo = MemberRepository(db, viewer_role=viewer_role)

    @staticmethod
    def unrestricted(db: Session) -> MemberVisibilityService:
        return MemberVisibilityService(db, viewer_role=UserRole.SUPER_ADMIN.value)

    def require_visible_member_id(self, member_id: int) -> Member:
        member = self._member_repo.get_member_by_id(member_id)
        if not member:
            raise MemberNotFoundError("Member not found")
        return member