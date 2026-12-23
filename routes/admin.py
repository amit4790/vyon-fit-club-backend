"""
Admin routes for VYON FIT CLUB.
Handles admin dashboard and management endpoints.
"""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from database import get_db
from dependencies import (
    get_attendance_service,
    get_current_session,
    get_invoice_service,
    get_member_export_service,
    get_member_service,
    get_subscription_service,
    get_trainer_service,
    require_admin_access,
    require_super_admin,
)
from services.auth_service import SessionPayload
from models import User
from schemas.profile import AdminProfileResponse
from schemas.admin_user import AdminCreateRequest, AdminUserOperationResponse, AdminUserResponse
from schemas.device import (
    DeviceAttendanceRecordResponse,
    DeviceAttendanceResponse,
    DeviceStatusData,
    DeviceStatusResponse,
    DeviceUserResponse,
    DeviceUsersResponse,
    MemberDeviceMappingData,
    MemberDeviceMappingRequest,
    MemberDeviceMappingResponse,
    MemberDeviceUnlinkRequest,
)
from schemas.member import (
    ActiveMembershipSummary,
    MemberCreateRequest,
    MemberDeleteResponse,
    MemberListResponse,
    MemberOperationResponse,
    MemberResponse,
    MemberUpdateRequest,
    PaginationMeta,
)
from schemas.invoice import (
    CapturePaymentRequest,
    CapturePaymentResponse,
    InvoiceListResponse,
    InvoiceOperationResponse,
    InvoiceStatusUpdateRequest,
)
from schemas.report import ReportsSummaryResponse, UpdateTargetRevenueRequest, UpdateTargetRevenueResponse
from schemas.subscription import (
    AssignSubscriptionRequest,
    ConvertMembershipRequest,
    CancelSubscriptionResponse,
    ChangeSubscriptionPlanRequest,
    ExpiringSubscriptionsResponse,
    MemberSubscriptionsResponse,
    PlanCatalogResponse,
    PlanOptionOperationResponse,
    PlanPriceUpdateRequest,
    SubscriptionOperationResponse,
)
from schemas.attendance import (
    AttendancePunchDetailRow,
    AttendancePurgeResponse,
    DailyAttendanceDetailResponse,
    DailyAttendanceResponse,
    DailyAttendanceRow,
    MonthlyAttendanceResponse,
    MonthlyAttendanceRow,
)
from schemas.trainer import (
    TrainerCreateRequest,
    TrainerDeleteResponse,
    TrainerDeviceSyncResponse,
    TrainerListResponse,
    TrainerOperationResponse,
    TrainerResponse,
    TrainerUpdateRequest,
)
from schemas.trainer_detail import (
    AssignMemberToTrainerRequest,
    AssignMemberToTrainerResponse,
    TrainerAssignedMember,
    TrainerDetailOperationResponse,
    TrainerDetailResponse,
    UnassignMemberFromTrainerResponse,
)
from services.member_export_service import MemberExportService
from services.member_service import (
    DuplicateDeviceIdentifierError,
    DuplicateMobileError,
    InvalidDeviceMappingError,
    MemberNotFoundError,
    MemberService,
)
from services.admin_user_service import AdminUserService, DuplicateAdminEmailError, DuplicateAdminPhoneError
from services.device_service import (
    DeviceConnectionError,
    DeviceDependencyError,
    DeviceNotFoundError,
    DeviceOperationError,
    DeviceService,
    DeviceValidationError,
)
from services.report_service import ReportService
from core.device_member_visibility import device_user_visible_to_viewer, visible_member_ids_for_device_users
from core.device_time import to_device_local
from services.attendance_service import AttendanceService, RETENTION_DAYS
from services.invoice_service import (
    InvalidPaymentAmountError,
    InvalidInvoiceStatusTransitionError,
    InvoiceNotFoundError,
    InvoiceService,
    SubscriptionNotFoundError,
)
from services.invoice_whatsapp_intent_service import (
    InvoiceWhatsappIntentConfigurationError,
    InvoiceWhatsappIntentError,
)
from services.membership_lifecycle_service import (
    EffectiveMembershipConflictError,
    InvalidLifecycleTransitionError,
)
from services.subscription_service import (
    MemberNotFoundError as SubscriptionMemberNotFoundError,
    PlanNotFoundError,
    SubscriptionConflictError,
    SubscriptionNotFoundError as SubscriptionLookupError,
    SubscriptionService,
)
from services.trainer_service import (
    DuplicateTrainerEmailError,
    DuplicateTrainerPhoneError,
    MemberAlreadyAssignedError,
    MemberNotFoundError as TrainerMemberNotFoundError,
    TrainerNotFoundError,
    TrainerService,
)

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin_access)])


def _raise_device_http_exception(exc: Exception) -> None:
    if isinstance(exc, DeviceValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if isinstance(exc, DeviceNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


def _to_member_response(member, membership_summary=None) -> MemberResponse:
    active_memberships: list[ActiveMembershipSummary] = []
    membership_status = None
    current_plan_label = None
    membership_start_date = None
    membership_expiry_date = None
    payment_status = None
    focus_subscription_id = None

    if membership_summary is not None:
        membership_status = membership_summary.status_key
        current_plan_label = membership_summary.plan_label
        membership_start_date = membership_summary.start_date
        membership_expiry_date = membership_summary.end_date
        payment_status = membership_summary.payment_status
        focus_subscription_id = membership_summary.focus_subscription_id
        active_memberships = [
            ActiveMembershipSummary(
                subscription_id=item.subscription_id,
                plan_label=item.plan_label,
                end_date=item.end_date,
            )
            for item in membership_summary.active_memberships
        ]

    return MemberResponse(
        id=member.id,
        full_name=member.full_name,
        mobile_number=member.mobile_number,
        joining_date=member.joined_at,
        status=member.status,
        email=member.email,
        date_of_birth=member.date_of_birth,
        gender=member.gender,
        address=member.address,
        emergency_contact=member.emergency_contact,
        emergency_phone=member.emergency_phone,
        notes=member.notes,
        device_user_id=member.device_user_id,
        device_uid=member.device_uid,
        device_card=member.device_card,
        device_sync_status=member.device_sync_status,
        membership_status=membership_status,
        current_plan_label=current_plan_label,
        membership_start_date=membership_start_date,
        membership_expiry_date=membership_expiry_date,
        payment_status=payment_status,
        focus_subscription_id=focus_subscription_id,
        active_memberships=active_memberships,
    )


def _to_member_device_mapping_response(member, message: str) -> MemberDeviceMappingResponse:
    return MemberDeviceMappingResponse(
        message=message,
        data=MemberDeviceMappingData(
            member_id=member.id,
            device_user_id=member.device_user_id,
            device_uid=member.device_uid,
            device_card=member.device_card,
            device_sync_status=member.device_sync_status,
            last_device_sync_at=member.last_device_sync_at,
        ),
    )


@router.get("/dashboard")
async def get_admin_dashboard():
    """
    Get admin dashboard data.
    """
    return {
        "message": "Admin dashboard",
        "data": {
            "total_members": 150,
            "active_trainers": 12,
            "revenue_month": "$15,000",
            "occupancy_rate": "85%"
        }
    }


@router.get("/profile", response_model=AdminProfileResponse)
def get_admin_profile(
    session=Depends(get_current_session),
    db: Session = Depends(get_db),
) -> AdminProfileResponse:
    user = db.execute(select(User).where(User.id == int(session.user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    return AdminProfileResponse(
        id=user.id,
        full_name=user.full_name,
        email=user.email,
        phone_number=user.phone_number,
        role=user.role,
        is_active=user.is_active,
        joined_date=user.created_at.isoformat(),
    )


@router.get("/device/status", response_model=DeviceStatusResponse)
def get_device_status() -> DeviceStatusResponse:
    """Return live connection and device metadata for the configured ZKTeco device."""
    service = DeviceService()

    try:
        status_payload = service.get_status()
    finally:
        try:
            service.disconnect()
        except DeviceOperationError as exc:
            _raise_device_http_exception(exc)

    return DeviceStatusResponse(
        message="ZKTeco device status fetched successfully" if status_payload.connected else "ZKTeco device unavailable",
        data=DeviceStatusData(
            connected=status_payload.connected,
            device_model=status_payload.device_model,
            serial_number=status_payload.serial_number,
            firmware_version=status_payload.firmware_version,
            platform=status_payload.platform,
            face_algorithm_version=status_payload.face_algorithm_version,
            current_device_time=status_payload.current_device_time,
            user_count=status_payload.user_count,
            connection_error=status_payload.connection_error,
        ),
    )


@router.get("/device/users", response_model=DeviceUsersResponse)
def get_device_users(
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> DeviceUsersResponse:
    """Return the current user list from the configured ZKTeco device."""
    service = DeviceService()

    try:
        users = service.get_users()
    except (DeviceDependencyError, DeviceConnectionError, DeviceOperationError) as exc:
        _raise_device_http_exception(exc)
    finally:
        try:
            service.disconnect()
        except DeviceOperationError as exc:
            _raise_device_http_exception(exc)

    visible_member_ids = visible_member_ids_for_device_users(
        db, [user.user_id for user in users], session.role
    )
    return DeviceUsersResponse(
        message="ZKTeco device users fetched successfully",
        data=[
            DeviceUserResponse(
                uid=user.uid,
                user_id=user.user_id,
                name=user.name,
                privilege=user.privilege,
                card=user.card,
            )
            for user in users
            if device_user_visible_to_viewer(db, user.user_id, session.role, visible_member_ids)
        ],
    )


@router.get("/device/attendance", response_model=DeviceAttendanceResponse)
def get_device_attendance(
    limit: int | None = Query(None, ge=1, le=1000, description="Optional maximum records from latest attendance logs"),
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> DeviceAttendanceResponse:
    """Return attendance records from the configured ZKTeco device."""
    service = DeviceService()

    try:
        rows = service.get_attendance(limit=limit)
    except (DeviceDependencyError, DeviceConnectionError, DeviceOperationError, DeviceValidationError) as exc:
        _raise_device_http_exception(exc)
    finally:
        try:
            service.disconnect()
        except DeviceOperationError as exc:
            _raise_device_http_exception(exc)

    visible_member_ids = visible_member_ids_for_device_users(
        db, [row.user_id for row in rows], session.role
    )
    return DeviceAttendanceResponse(
        message="ZKTeco attendance fetched successfully",
        data=[
            DeviceAttendanceRecordResponse(
                uid=row.uid,
                user_id=row.user_id,
                timestamp=row.timestamp,
                status=row.status,
                punch=row.punch,
            )
            for row in rows
            if device_user_visible_to_viewer(db, row.user_id, session.role, visible_member_ids)
        ],
    )


@router.put("/members/{member_id}/device-mapping", response_model=MemberDeviceMappingResponse)
def upsert_member_device_mapping(
    member_id: int,
    payload: MemberDeviceMappingRequest,
    member_service: MemberService = Depends(get_member_service),
    db: Session = Depends(get_db),
) -> MemberDeviceMappingResponse:
    """Link a member profile to device identifiers, optionally pushing to the physical device."""
    try:
        member = member_service.get_member_or_raise(member_id)
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    expected_device_user_id = str(member.id)
    normalized_device_user_id = payload.device_user_id.strip() if payload.device_user_id else expected_device_user_id
    mapping_uid = payload.device_uid
    mapping_card = payload.device_card

    if normalized_device_user_id != expected_device_user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Device user id must match member id for this implementation",
        )

    sync_status = "mapped"
    update_sync_timestamp = False

    if payload.push_to_device:
        service = DeviceService()
        try:
            created_user = service.create_user(
                uid=mapping_uid,
                user_id=expected_device_user_id,
                name=member.full_name,
                privilege=0,
                password="",
                card=0,
            )

            if mapping_uid is None and created_user.uid:
                mapping_uid = created_user.uid
            normalized_device_user_id = expected_device_user_id

            sync_status = "synced"
            update_sync_timestamp = True
        except (DeviceDependencyError, DeviceConnectionError, DeviceOperationError, DeviceValidationError) as exc:
            _raise_device_http_exception(exc)
        finally:
            try:
                service.disconnect()
            except DeviceOperationError as exc:
                _raise_device_http_exception(exc)

    try:
        updated_member = member_service.upsert_device_mapping(
            member_id=member_id,
            device_user_id=normalized_device_user_id,
            device_uid=mapping_uid,
            device_card=mapping_card,
            sync_status=sync_status,
            update_sync_timestamp=update_sync_timestamp,
        )
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidDeviceMappingError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except DuplicateDeviceIdentifierError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return _to_member_device_mapping_response(updated_member, "Member-device mapping updated successfully")


@router.delete("/members/{member_id}/device-mapping", response_model=MemberDeviceMappingResponse)
def clear_member_device_mapping(
    member_id: int,
    payload: MemberDeviceUnlinkRequest,
    member_service: MemberService = Depends(get_member_service),
    db: Session = Depends(get_db),
) -> MemberDeviceMappingResponse:
    """Unlink a member profile from device identifiers, optionally deleting the user from device."""

    try:
        member = member_service.get_member_or_raise(member_id)
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    if payload.delete_from_device:
        if member.device_uid is None and not member.device_user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Member has no device identifiers to delete from device",
            )

        service = DeviceService()
        try:
            service.delete_user(uid=member.device_uid, user_id=member.device_user_id)
        except (DeviceDependencyError, DeviceConnectionError, DeviceOperationError, DeviceValidationError) as exc:
            _raise_device_http_exception(exc)
        finally:
            try:
                service.disconnect()
            except DeviceOperationError as exc:
                _raise_device_http_exception(exc)

    updated_member = member_service.clear_device_mapping(
        member_id=member_id,
        sync_status="unlinked",
    )
    return _to_member_device_mapping_response(updated_member, "Member-device mapping cleared successfully")


@router.get("/members")
def get_members(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(10, ge=1, le=500, description="Items per page"),
    search: str | None = Query(None, description="Search by member ID, name or mobile number"),
    membership_status: str | None = Query(
        None,
        description=(
            "Filter by membership display status: "
            "active, active_pending_payment, inactive_unpaid, expired, none"
        ),
    ),
    sort: str | None = Query(
        None,
        description="Sort order: expiry (soonest membership end date first). Default is newest members first.",
    ),
    service: MemberService = Depends(get_member_service),
) -> MemberListResponse:
    """
    Get paginated list of members.
    """
    try:
        members, total_items, summaries = service.list_members(
            page=page,
            page_size=page_size,
            search=search,
            membership_status=membership_status,
            sort=sort,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    total_pages = total_items // page_size + (1 if total_items % page_size else 0)
    if total_items == 0:
        total_pages = 0

    return MemberListResponse(
        message="Members list",
        data=[_to_member_response(member, summaries.get(member.id)) for member in members],
        pagination=PaginationMeta(
            page=page,
            page_size=page_size,
            total_items=total_items,
            total_pages=total_pages,
        ),
    )


@router.get("/members/export")
def export_members(export_service: MemberExportService = Depends(get_member_export_service)) -> Response:
    """Download all members as Excel, sorted by membership end date (soonest first)."""
    workbook_bytes = export_service.build_xlsx()
    filename = f"vyon-members-{date.today().isoformat()}.xlsx"
    return Response(
        content=workbook_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/members/{member_id}", response_model=MemberOperationResponse)
def get_member_by_id(
    member_id: int,
    service: MemberService = Depends(get_member_service),
) -> MemberOperationResponse:
    try:
        member = service.get_member_or_raise(member_id)
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return MemberOperationResponse(
        message="Member details",
        data=_to_member_response(member),
    )


@router.post("/members", response_model=MemberOperationResponse, status_code=status.HTTP_201_CREATED)
def create_member(
    payload: MemberCreateRequest,
    service: MemberService = Depends(get_member_service),
) -> MemberOperationResponse:
    """
    Create a new member.
    """

    try:
        member = service.create_member(payload)
    except DuplicateMobileError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return MemberOperationResponse(
        message="Member created successfully",
        data=_to_member_response(member),
    )


@router.put("/members/{member_id}", response_model=MemberOperationResponse)
def update_member(
    member_id: int,
    payload: MemberUpdateRequest,
    service: MemberService = Depends(get_member_service),
) -> MemberOperationResponse:
    """
    Update an existing member.
    """

    try:
        member = service.update_member(member_id, payload)
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DuplicateMobileError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return MemberOperationResponse(
        message="Member updated successfully",
        data=_to_member_response(member),
    )


@router.delete("/members/{member_id}", response_model=MemberDeleteResponse)
def delete_member(
    member_id: int,
    service: MemberService = Depends(get_member_service),
) -> MemberDeleteResponse:
    """
    Soft-delete a member and permanently remove associated memberships/invoices.
    """

    try:
        service.delete_member(member_id)
    except MemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return MemberDeleteResponse(message="Member deleted successfully")


@router.get("/plans", response_model=PlanCatalogResponse)
def get_plan_catalog(db: Session = Depends(get_db)) -> PlanCatalogResponse:
    """Get active membership plan catalog."""
    service = SubscriptionService(db)
    catalog = service.get_plan_catalog()
    return PlanCatalogResponse(message="Plan catalog", data=catalog)


@router.patch("/plans/{plan_id}", response_model=PlanOptionOperationResponse)
def update_plan_price(
    plan_id: int,
    payload: PlanPriceUpdateRequest,
    db: Session = Depends(get_db),
) -> PlanOptionOperationResponse:
    """Update membership plan pricing."""
    service = SubscriptionService(db)

    try:
        option = service.update_plan_pricing(
            plan_id=plan_id,
            base_price=payload.base_price,
            tax_percent=payload.tax_percent,
        )
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return PlanOptionOperationResponse(message="Plan pricing updated successfully", data=option)


@router.post(
    "/members/{member_id}/subscriptions",
    response_model=SubscriptionOperationResponse,
    status_code=status.HTTP_201_CREATED,
)
def assign_member_subscription(
    member_id: int,
    payload: AssignSubscriptionRequest,
    service: SubscriptionService = Depends(get_subscription_service),
) -> SubscriptionOperationResponse:
    """Assign a membership subscription to a member."""

    try:
        subscription, notifications = service.assign_subscription(
            member_id=member_id,
            plan_id=payload.plan_id,
            start_date=payload.start_date,
            duration_value=payload.duration_value,
            duration_unit=payload.duration_unit,
            bonus_duration_value=payload.bonus_duration_value,
            bonus_duration_unit=payload.bonus_duration_unit,
            assignment_intent=payload.assignment_intent,
        )
    except SubscriptionMemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SubscriptionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EffectiveMembershipConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidLifecycleTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return SubscriptionOperationResponse(
        message="Subscription assigned successfully",
        data=subscription,
        notifications=notifications,
    )


@router.post(
    "/members/{member_id}/subscriptions/convert",
    response_model=SubscriptionOperationResponse,
    status_code=status.HTTP_201_CREATED,
)
def convert_member_membership(
    member_id: int,
    payload: ConvertMembershipRequest,
    service: SubscriptionService = Depends(get_subscription_service),
) -> SubscriptionOperationResponse:
    """Convert membership: pause current effective plan and start the new plan immediately."""

    try:
        subscription, notifications = service.convert_membership(
            member_id=member_id,
            plan_id=payload.plan_id,
            start_date=payload.start_date,
            duration_value=payload.duration_value,
            duration_unit=payload.duration_unit,
            bonus_duration_value=payload.bonus_duration_value,
            bonus_duration_unit=payload.bonus_duration_unit,
        )
    except SubscriptionMemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SubscriptionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except EffectiveMembershipConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidLifecycleTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return SubscriptionOperationResponse(
        message="Membership converted successfully",
        data=subscription,
        notifications=notifications,
    )


@router.patch(
    "/subscriptions/{subscription_id}/plan",
    response_model=SubscriptionOperationResponse,
)
def change_subscription_plan(
    subscription_id: int,
    payload: ChangeSubscriptionPlanRequest,
    service: SubscriptionService = Depends(get_subscription_service),
) -> SubscriptionOperationResponse:
    """Change the membership plan on an existing subscription."""

    try:
        subscription = service.change_subscription_plan(
            subscription_id=subscription_id,
            plan_id=payload.plan_id,
            start_date=payload.start_date,
            duration_value=payload.duration_value,
            duration_unit=payload.duration_unit,
            bonus_duration_value=payload.bonus_duration_value,
            bonus_duration_unit=payload.bonus_duration_unit,
        )
    except SubscriptionLookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SubscriptionConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidLifecycleTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return SubscriptionOperationResponse(
        message="Subscription plan updated successfully",
        data=subscription,
        notifications=[],
    )


@router.post(
    "/subscriptions/{subscription_id}/cancel",
    response_model=CancelSubscriptionResponse,
)
def cancel_subscription(
    subscription_id: int,
    service: SubscriptionService = Depends(get_subscription_service),
) -> CancelSubscriptionResponse:
    """
    Immediately cancel the effective active subscription and resume any paused predecessor.

    Historical invoices are unchanged. Idempotent when the subscription is already cancelled.
    """
    try:
        subscription = service.cancel_subscription(subscription_id=subscription_id)
    except SubscriptionLookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidLifecycleTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return CancelSubscriptionResponse(
        message="Subscription cancelled successfully",
        data=subscription,
    )


@router.get("/members/{member_id}/subscriptions", response_model=MemberSubscriptionsResponse)
def get_member_subscriptions(
    member_id: int,
    member_service: MemberService = Depends(get_member_service),
    service: SubscriptionService = Depends(get_subscription_service),
) -> MemberSubscriptionsResponse:
    """Get all subscriptions for a specific member."""

    try:
        member_service.get_member_or_raise(member_id)
        subscriptions = service.get_member_subscriptions(member_id)
    except (MemberNotFoundError, SubscriptionMemberNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return MemberSubscriptionsResponse(message="Member subscriptions", data=subscriptions)


@router.get("/subscriptions/expiring", response_model=ExpiringSubscriptionsResponse)
def get_expiring_subscriptions(
    days: int = Query(7, ge=1, le=90, description="Lookahead window in days"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(10, ge=1, le=500, description="Items per page"),
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> ExpiringSubscriptionsResponse:
    """Get active subscriptions expiring within the configured window."""
    service = SubscriptionService(db, viewer_role=session.role)
    result = service.get_expiring_subscriptions(days=days, page=page, page_size=page_size)

    total_pages = result.total_items // page_size + (1 if result.total_items % page_size else 0)
    if result.total_items == 0:
        total_pages = 0

    return ExpiringSubscriptionsResponse(
        message="Expiring subscriptions",
        data=result.items,
        pagination={
            "page": page,
            "page_size": page_size,
            "total_items": result.total_items,
            "total_pages": total_pages,
            "days": days,
        },
    )


@router.get("/subscriptions/expiring/export")
def export_expiring_subscriptions(
    days: int = Query(30, ge=1, le=90, description="Lookahead window in days"),
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> Response:
    """Download Excel of all active subscriptions expiring within the window."""
    service = SubscriptionService(db, viewer_role=session.role)
    content = service.build_expiring_subscriptions_xlsx(days=days)
    filename = f"expiring-subscriptions-next-{days}-days.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/subscriptions/{subscription_id:int}", response_model=SubscriptionOperationResponse)
def get_subscription_by_id(
    subscription_id: int,
    service: SubscriptionService = Depends(get_subscription_service),
) -> SubscriptionOperationResponse:
    """Get a subscription record by id."""
    try:
        subscription = service._subscription_visible_or_raise(subscription_id)
    except SubscriptionLookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found") from exc

    return SubscriptionOperationResponse(
        message="Subscription details",
        data=service._to_subscription_response(subscription),
        notifications=[],
    )


@router.post(
    "/subscriptions/{subscription_id}/payment",
    response_model=CapturePaymentResponse,
)
def capture_subscription_payment(
    subscription_id: int,
    payload: CapturePaymentRequest,
    service: InvoiceService = Depends(get_invoice_service),
) -> CapturePaymentResponse:
    """Capture payment details for a subscription and generate invoice PDF."""
    try:
        invoice = service.capture_payment_for_subscription(subscription_id=subscription_id, payload=payload)
    except SubscriptionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidPaymentAmountError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except InvoiceWhatsappIntentConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except InvoiceWhatsappIntentError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    return CapturePaymentResponse(message="Payment saved successfully", data=invoice)


@router.get("/reports/summary", response_model=ReportsSummaryResponse)
def get_reports_summary(
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> ReportsSummaryResponse:
    """Get live summary metrics for reports module."""
    summary = ReportService(db, viewer_role=session.role).get_summary()
    return ReportsSummaryResponse(message="Reports summary", data=summary)


@router.patch("/reports/target-revenue", response_model=UpdateTargetRevenueResponse)
def update_target_revenue(
    payload: UpdateTargetRevenueRequest,
    session: SessionPayload = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> UpdateTargetRevenueResponse:
    """Update editable target revenue used by Reports."""
    summary = ReportService(db, viewer_role=session.role).update_target_revenue(payload.target_revenue)
    return UpdateTargetRevenueResponse(message="Target revenue updated", data=summary)


def _parse_attendance_person_type(person_type: str) -> str:
    value = (person_type or "trainer").strip().lower()
    if value not in {"trainer", "member"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="person_type must be trainer or member",
        )
    return value


@router.get("/attendance/daily", response_model=DailyAttendanceResponse)
def get_daily_attendance(
    day: str = Query(..., description="Date in YYYY-MM-DD"),
    person_type: str = Query("trainer", description="trainer or member"),
    attendance: AttendanceService = Depends(get_attendance_service),
) -> DailyAttendanceResponse:
    """Check-ins for a single day (first punch per person)."""
    from datetime import date as date_cls

    try:
        parsed_day = date_cls.fromisoformat(day)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid date") from exc

    normalized = _parse_attendance_person_type(person_type)
    rows = attendance.get_daily_attendance(parsed_day, normalized)
    label = "trainer" if normalized == "trainer" else "member"
    return DailyAttendanceResponse(
        message=f"Daily {label} attendance",
        date=parsed_day.isoformat(),
        data=[
            DailyAttendanceRow(
                person_id=row.person_id,
                person_name=row.person_name,
                specialization=row.specialization,
                phone_number=row.phone_number,
                pin=row.pin,
                # Always expose gym-local IST so FE/export stay aligned.
                punched_at=to_device_local(row.punched_at),
                is_late=row.is_late,
            )
            for row in rows
        ],
    )


@router.get("/attendance/daily/detail", response_model=DailyAttendanceDetailResponse)
def get_daily_attendance_detail(
    day: str = Query(..., description="Date in YYYY-MM-DD"),
    person_type: str = Query(..., description="trainer or member"),
    person_id: int = Query(..., ge=1),
    attendance: AttendanceService = Depends(get_attendance_service),
) -> DailyAttendanceDetailResponse:
    """All biometric punches for one person on a gym-local day."""
    from datetime import date as date_cls

    try:
        parsed_day = date_cls.fromisoformat(day)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid date") from exc

    normalized = _parse_attendance_person_type(person_type)
    summary_rows = attendance.get_daily_attendance(parsed_day, normalized)
    person_name = next(
        (row.person_name for row in summary_rows if row.person_id == person_id),
        None,
    )
    if person_name is None:
        punches = attendance.get_person_day_punches(parsed_day, normalized, person_id)
        if not punches:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No attendance for this person on this day")
        person_name = f"{'Trainer' if normalized == 'trainer' else 'Member'} #{person_id}"
    else:
        punches = attendance.get_person_day_punches(parsed_day, normalized, person_id)

    return DailyAttendanceDetailResponse(
        message="Daily attendance detail",
        date=parsed_day.isoformat(),
        person_type=normalized,
        person_id=person_id,
        person_name=person_name,
        data=[
            AttendancePunchDetailRow(
                punched_at=to_device_local(punch.punched_at),
                pin=punch.pin,
                is_late=punch.is_late,
            )
            for punch in punches
        ],
    )


@router.get("/attendance/monthly", response_model=MonthlyAttendanceResponse)
def get_monthly_attendance(
    year: int = Query(..., ge=2020, le=2100),
    month: int = Query(..., ge=1, le=12),
    person_type: str = Query("trainer", description="trainer or member"),
    attendance: AttendanceService = Depends(get_attendance_service),
) -> MonthlyAttendanceResponse:
    """Monthly attendance summary."""
    normalized = _parse_attendance_person_type(person_type)
    rows = attendance.get_monthly_summary(year, month, normalized)
    label = "trainer" if normalized == "trainer" else "member"
    return MonthlyAttendanceResponse(
        message=f"Monthly {label} attendance",
        year=year,
        month=month,
        data=[
            MonthlyAttendanceRow(
                person_id=row.person_id,
                person_name=row.person_name,
                specialization=row.specialization,
                phone_number=row.phone_number,
                days_present=row.days_present,
                on_time_days=row.on_time_days,
                late_days=row.late_days,
                last_check_in=to_device_local(row.last_check_in) if row.last_check_in else None,
            )
            for row in rows
        ],
    )


@router.get("/attendance/export")
def export_monthly_attendance(
    year: int = Query(..., ge=2020, le=2100),
    month: int = Query(..., ge=1, le=12),
    person_type: str = Query("trainer", description="trainer or member"),
    attendance: AttendanceService = Depends(get_attendance_service),
) -> Response:
    """Download attendance CSV for a month within the retention window."""
    from datetime import date as date_cls

    today = date_cls.today()
    requested = date_cls(year, month, 1)
    oldest_allowed = date_cls(today.year, today.month, 1)
    # Allow current month and previous 2 months (approx 3-month window).
    for _ in range(2):
        if oldest_allowed.month == 1:
            oldest_allowed = date_cls(oldest_allowed.year - 1, 12, 1)
        else:
            oldest_allowed = date_cls(oldest_allowed.year, oldest_allowed.month - 1, 1)

    if requested < oldest_allowed or requested > date_cls(today.year, today.month, 1):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Export is limited to the last {RETENTION_DAYS // 30} months of attendance data",
        )

    normalized = _parse_attendance_person_type(person_type)
    csv_text = attendance.build_month_csv(year, month, normalized)
    filename = f"{normalized}-attendance-{year}-{month:02d}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/attendance/export/daily")
def export_daily_attendance(
    day: str = Query(..., description="Date in YYYY-MM-DD"),
    person_type: str = Query("trainer", description="trainer or member"),
    attendance: AttendanceService = Depends(get_attendance_service),
) -> Response:
    """Download attendance CSV for a single gym-local day."""
    from datetime import date as date_cls, timedelta

    try:
        parsed_day = date_cls.fromisoformat(day)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid date") from exc

    today = date_cls.today()
    oldest_allowed = today - timedelta(days=RETENTION_DAYS)
    if parsed_day < oldest_allowed or parsed_day > today:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Daily export is limited to the last {RETENTION_DAYS} days",
        )

    normalized = _parse_attendance_person_type(person_type)
    csv_text = attendance.build_day_csv(parsed_day, normalized)
    filename = f"{normalized}-attendance-{parsed_day.isoformat()}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/attendance/purge", response_model=AttendancePurgeResponse)
def purge_old_attendance(db: Session = Depends(get_db)) -> AttendancePurgeResponse:
    """Delete punches older than the calendar retention window (run monthly, not daily)."""
    result = AttendanceService(db).purge_old_records()
    return AttendancePurgeResponse(
        message="Old attendance data purged",
        punches_deleted=result["punches_deleted"],
        raw_logs_deleted=result["raw_logs_deleted"],
        retention_days=result["retention_days"],
        punch_retention_days=result["punch_retention_days"],
        punch_retention_months=result["punch_retention_months"],
        raw_log_retention_days=result["raw_log_retention_days"],
    )


@router.get("/invoices", response_model=InvoiceListResponse)
def get_invoices(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(10, ge=1, le=500, description="Items per page"),
    status_filter: str | None = Query(None, alias="status", description="Invoice status filter"),
    member_id: int | None = Query(None, ge=1, description="Filter by member id"),
    service: InvoiceService = Depends(get_invoice_service),
) -> InvoiceListResponse:
    """Get paginated invoices with optional filters."""
    invoices, total_items = service.list_invoices(
        page=page,
        page_size=page_size,
        status=status_filter,
        member_id=member_id,
    )

    total_pages = total_items // page_size + (1 if total_items % page_size else 0)
    if total_items == 0:
        total_pages = 0

    return InvoiceListResponse(
        message="Invoices list",
        data=invoices,
        pagination={
            "page": page,
            "page_size": page_size,
            "total_items": total_items,
            "total_pages": total_pages,
        },
    )


@router.get("/invoices/{invoice_id}", response_model=InvoiceOperationResponse)
def get_invoice_by_id(
    invoice_id: int,
    service: InvoiceService = Depends(get_invoice_service),
) -> InvoiceOperationResponse:
    """Get invoice details by id."""

    try:
        invoice = service.get_invoice(invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return InvoiceOperationResponse(message="Invoice details", data=invoice, notifications=[])


@router.get("/invoices/{invoice_id}/download")
def download_invoice(
    invoice_id: int,
    service: InvoiceService = Depends(get_invoice_service),
) -> FileResponse:
    """Download generated invoice PDF."""

    try:
        pdf_path = service.get_invoice_pdf_path(invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return FileResponse(
        path=pdf_path,
        media_type="application/pdf",
        filename=f"invoice-{invoice_id}.pdf",
    )


@router.patch("/invoices/{invoice_id}/status", response_model=InvoiceOperationResponse)
def update_invoice_status(
    invoice_id: int,
    payload: InvoiceStatusUpdateRequest,
    service: InvoiceService = Depends(get_invoice_service),
) -> InvoiceOperationResponse:
    """Update invoice payment status."""

    try:
        invoice, notifications = service.update_invoice_status(invoice_id, payload.status)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidInvoiceStatusTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return InvoiceOperationResponse(
        message="Invoice status updated successfully",
        data=invoice,
        notifications=service.delivery_results_to_dict(notifications),
    )


@router.post("/invoices/{invoice_id}/resend", response_model=InvoiceOperationResponse)
def resend_invoice(
    invoice_id: int,
    service: InvoiceService = Depends(get_invoice_service),
) -> InvoiceOperationResponse:
    """Resend invoice notifications over dummy email and SMS channels."""

    try:
        invoice, notifications = service.resend_invoice(invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return InvoiceOperationResponse(
        message="Invoice resent successfully",
        data=invoice,
        notifications=service.delivery_results_to_dict(notifications),
    )


@router.get("/trainers", response_model=TrainerListResponse)
def get_trainers(service: TrainerService = Depends(get_trainer_service)) -> TrainerListResponse:
    """Get list of all trainers."""
    trainers = service.list_trainers()

    return TrainerListResponse(
        message="Trainers list",
        data=[
            TrainerResponse(
                id=trainer.id,
                full_name=trainer.full_name,
                email=trainer.email,
                phone_number=trainer.phone_number,
                specialization=trainer.specialization,
                role=trainer.role,
                is_active=trainer.is_active,
                assigned_member_count=service.get_assigned_member_count(trainer.id),
            )
            for trainer in trainers
        ],
    )


@router.post("/trainers/sync-devices", response_model=TrainerDeviceSyncResponse)
def sync_trainers_to_devices(db: Session = Depends(get_db)) -> TrainerDeviceSyncResponse:
    """Queue USERINFO for all active trainers (PIN = 50000 + id)."""
    result = TrainerService(db).sync_all_active_trainers_to_devices()
    return TrainerDeviceSyncResponse(
        message="Active trainers queued for device sync",
        trainers_queued=result["trainers_queued"],
        commands_queued=result["commands_queued"],
        trainers_failed=result.get("trainers_failed", 0),
        command_failures=result.get("command_failures", 0),
    )


@router.get("/trainers/{trainer_id}", response_model=TrainerDetailOperationResponse)
def get_trainer_by_id(
    trainer_id: int,
    service: TrainerService = Depends(get_trainer_service),
) -> TrainerDetailOperationResponse:
    trainer = service.repository.get_trainer_by_id(trainer_id)
    if not trainer:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trainer not found")

    assigned_members = service.get_trainer_assigned_members(trainer_id)
    return TrainerDetailOperationResponse(
        message="Trainer details",
        data=TrainerDetailResponse(
            id=trainer.id,
            full_name=trainer.full_name,
            email=trainer.email,
            phone_number=trainer.phone_number,
            specialization=trainer.specialization,
            role=trainer.role,
            is_active=trainer.is_active,
            assigned_member_count=len(assigned_members),
            assigned_members=[
                TrainerAssignedMember(
                    id=item.id,
                    full_name=item.full_name,
                    mobile_number=item.mobile_number,
                    status=item.status,
                    assigned_at=item.trainer_assigned_at,
                )
                for item in assigned_members
            ],
        ),
    )


@router.get("/trainers/{trainer_id}/assignable-members")
def search_assignable_members_for_trainer(
    trainer_id: int,
    search: str | None = Query(None, description="Search by name or mobile"),
    service: TrainerService = Depends(get_trainer_service),
):
    """Search active members that can be assigned to this trainer."""
    try:
        members = service.search_assignable_members(trainer_id, search=search)
    except TrainerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return {
        "message": "Assignable members",
        "data": [
            {
                "id": member.id,
                "full_name": member.full_name,
                "mobile_number": member.mobile_number,
                "status": member.status,
                "current_trainer_id": member.trainer_id,
            }
            for member in members
        ],
    }


@router.post(
    "/trainers/{trainer_id}/members",
    response_model=AssignMemberToTrainerResponse,
    status_code=status.HTTP_201_CREATED,
)
def assign_member_to_trainer(
    trainer_id: int,
    payload: AssignMemberToTrainerRequest,
    service: TrainerService = Depends(get_trainer_service),
) -> AssignMemberToTrainerResponse:
    """Assign a PT member to a trainer (brought by trainer or balanced assignment)."""
    try:
        member = service.assign_member(trainer_id, payload.member_id)
    except TrainerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TrainerMemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except MemberAlreadyAssignedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return AssignMemberToTrainerResponse(
        message="Member assigned to trainer",
        data=TrainerAssignedMember(
            id=member.id,
            full_name=member.full_name,
            mobile_number=member.mobile_number,
            status=member.status,
            assigned_at=member.trainer_assigned_at,
        ),
    )


@router.delete(
    "/trainers/{trainer_id}/members/{member_id}",
    response_model=UnassignMemberFromTrainerResponse,
)
def unassign_member_from_trainer(
    trainer_id: int,
    member_id: int,
    service: TrainerService = Depends(get_trainer_service),
) -> UnassignMemberFromTrainerResponse:
    """Remove a member from a trainer's PT list."""
    try:
        service.unassign_member(trainer_id, member_id)
    except TrainerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TrainerMemberNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return UnassignMemberFromTrainerResponse(message="Member unassigned from trainer")


@router.post("/users/admins", response_model=AdminUserOperationResponse, status_code=status.HTTP_201_CREATED)
def create_admin_user(
    payload: AdminCreateRequest,
    _session=Depends(require_super_admin),
    db: Session = Depends(get_db),
) -> AdminUserOperationResponse:
    """Create a new ADMIN user (SUPER_ADMIN only)."""
    service = AdminUserService(db)

    try:
        admin_user = service.create_admin_user(payload)
    except DuplicateAdminEmailError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DuplicateAdminPhoneError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return AdminUserOperationResponse(
        message="Admin created successfully",
        data=AdminUserResponse(
            id=admin_user.id,
            full_name=admin_user.full_name,
            email=admin_user.email,
            phone_number=admin_user.phone_number,
            role=admin_user.role,
            is_active=admin_user.is_active,
        ),
    )


@router.post("/trainers", response_model=TrainerOperationResponse, status_code=status.HTTP_201_CREATED)
def create_trainer(payload: TrainerCreateRequest, db: Session = Depends(get_db)) -> TrainerOperationResponse:
    """Create a new trainer."""
    service = TrainerService(db)

    try:
        trainer = service.create_trainer(payload)
    except DuplicateTrainerEmailError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DuplicateTrainerPhoneError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return TrainerOperationResponse(
        message="Trainer created successfully",
        data=TrainerResponse(
            id=trainer.id,
            full_name=trainer.full_name,
            email=trainer.email,
            phone_number=trainer.phone_number,
            specialization=trainer.specialization,
            role=trainer.role,
            is_active=trainer.is_active,
        ),
    )


@router.put("/trainers/{trainer_id}", response_model=TrainerOperationResponse)
def update_trainer(
    trainer_id: int,
    payload: TrainerUpdateRequest,
    db: Session = Depends(get_db),
) -> TrainerOperationResponse:
    """Update trainer details."""
    service = TrainerService(db)

    try:
        trainer = service.update_trainer(trainer_id, payload)
    except TrainerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except DuplicateTrainerEmailError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DuplicateTrainerPhoneError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return TrainerOperationResponse(
        message="Trainer updated successfully",
        data=TrainerResponse(
            id=trainer.id,
            full_name=trainer.full_name,
            email=trainer.email,
            phone_number=trainer.phone_number,
            specialization=trainer.specialization,
            role=trainer.role,
            is_active=trainer.is_active,
        ),
    )


@router.delete("/trainers/{trainer_id}", response_model=TrainerDeleteResponse)
def delete_trainer(trainer_id: int, db: Session = Depends(get_db)) -> TrainerDeleteResponse:
    """Soft-delete trainer by setting inactive state."""
    service = TrainerService(db)

    try:
        service.delete_trainer(trainer_id)
    except TrainerNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return TrainerDeleteResponse(message="Trainer deleted successfully")


@router.get("/classes")
async def get_classes():
    """
    Get list of all classes.
    """
    return {
        "message": "Classes list",
        "data": [
            {"id": 1, "name": "Morning Yoga", "trainer": "Sarah Johnson", "capacity": 20},
            {"id": 2, "name": "Evening Strength", "trainer": "John Smith", "capacity": 25},
            {"id": 3, "name": "HIIT Bootcamp", "trainer": "Sarah Johnson", "capacity": 15}
        ]
    }
