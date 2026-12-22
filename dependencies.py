"""
Dependency Injection
Centralized dependencies for request handling
"""

from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.authorization import can_access_admin, can_access_body_assessments, can_access_gym_tablet
from core.roles import UserRole
from database import get_db
from models import Member
from core.member_visibility import is_member_hidden_from_viewer
from services.auth_service import AuthService, InvalidTokenError, SessionPayload, TokenExpiredError
from services.member_service import MemberService
from services.invoice_service import InvoiceService
from services.member_export_service import MemberExportService

bearer_scheme = HTTPBearer(auto_error=False)


class RequestContext:
    """Context object for request information"""
    
    def __init__(self, user_role: Optional[str] = None, user_id: Optional[str] = None):
        self.user_role = user_role
        self.user_id = user_id


def get_request_context() -> RequestContext:
    """
    Get the current request context
    Can be extended with authentication later
    """
    return RequestContext()


def get_current_session(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> SessionPayload:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    try:
        return AuthService.decode_access_token(credentials.credentials)
    except TokenExpiredError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc


def require_admin_access(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if not can_access_admin(session.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
    return session


def require_super_admin(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if session.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")
    return session


def require_member_access(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if session.role != UserRole.MEMBER:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Member access required")
    return session


def require_trainer_access(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if session.role != UserRole.TRAINER:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Trainer access required")
    return session


def require_gym_tablet_access(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if not can_access_gym_tablet(session.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Gym tablet access required")
    return session


def require_body_assessment_access(session: SessionPayload = Depends(get_current_session)) -> SessionPayload:
    if not can_access_body_assessments(session.role):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Body assessment access required")
    return session


def require_linked_member_id(
    session: SessionPayload = Depends(require_member_access),
    db: Session = Depends(get_db),
) -> int:
    member = db.execute(
        select(Member).where(Member.user_id == int(session.user_id), Member.deleted_at.is_(None))
    ).scalar_one_or_none()
    if not member or is_member_hidden_from_viewer(db, member, session.role):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member profile not linked")
    return member.id


def get_member_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
) -> MemberService:
    return MemberService(db, viewer_role=session.role)


def get_invoice_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
) -> InvoiceService:
    return InvoiceService(db, viewer_role=session.role)


def get_member_export_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
) -> MemberExportService:
    return MemberExportService(db, viewer_role=session.role)


def get_trainer_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
):
    from services.trainer_service import TrainerService

    return TrainerService(db, viewer_role=session.role)


def get_attendance_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
):
    from services.attendance_service import AttendanceService

    return AttendanceService(db, viewer_role=session.role)


def get_subscription_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
):
    from services.subscription_service import SubscriptionService

    return SubscriptionService(db, viewer_role=session.role)


def get_body_assessment_service(
    db: Session = Depends(get_db),
    session: SessionPayload = Depends(get_current_session),
):
    from services.body_assessment_service import BodyAssessmentService

    return BodyAssessmentService(db, viewer_role=session.role)
