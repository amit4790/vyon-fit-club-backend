"""Internal cron endpoints (Render Cron Job / scheduled callers)."""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from core.config import settings
from database import get_db
from schemas.attendance import AttendancePurgeResponse
from schemas.subscription import ExpiredMembershipCronResponse, MorningDeviceAccessCronResponse
from services.attendance_service import AttendanceService
from services.subscription_service import SubscriptionService

router = APIRouter(prefix="/api/internal/cron", tags=["internal-cron"])


def _require_cron_secret(x_cron_secret: str | None) -> None:
    expected = (settings.cron_secret or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Cron secret is not configured",
        )
    provided = (x_cron_secret or "").strip()
    if len(provided) != len(expected) or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid cron secret",
        )


@router.post("/purge-attendance", response_model=AttendancePurgeResponse)
def cron_purge_attendance(
    db: Session = Depends(get_db),
    x_cron_secret: str | None = Header(default=None, alias="X-Cron-Secret"),
) -> AttendancePurgeResponse:
    """
    Purge punches outside the calendar retention window and trim raw device logs.

    Invoked by the existing Render Cron Job via ``scripts/run_expiry_sync.py night``
    (same job as membership expiry sync). Daily runs are intentional: raw device
    logs use a short rolling window, and idempotent purge is safe between month
    boundaries.

    Auth: header ``X-Cron-Secret`` must match ``CRON_SECRET``.
    """
    _require_cron_secret(x_cron_secret)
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


@router.post("/sync-expired-memberships", response_model=ExpiredMembershipCronResponse)
def cron_sync_expired_memberships(
    db: Session = Depends(get_db),
    x_cron_secret: str | None = Header(default=None, alias="X-Cron-Secret"),
) -> ExpiredMembershipCronResponse:
    """
    Expire overdue subscriptions, activate scheduled successors, then queue Group 2
  (denied) for members without effective membership. Never reactivates (Group 1).

    Intended schedule: nightly (e.g. 00:30 Asia/Kolkata). See ``docs/device-access-cron-jobs.md``.
    Auth: header ``X-Cron-Secret`` must match ``CRON_SECRET``.
    """
    _require_cron_secret(x_cron_secret)
    result = SubscriptionService(db).run_nightly_expired_membership_sync()
    return ExpiredMembershipCronResponse(
        message="Nightly membership expiry and device deactivation completed",
        run_date=str(result["run_date"]),
        subscriptions_marked_expired=int(result["subscriptions_marked_expired"]),
        members_device_synced=int(result["members_device_synced"]),
        members_disabled_on_device=int(result["members_disabled_on_device"]),
        members_still_enabled_on_device=int(result["members_still_enabled_on_device"]),
    )


@router.post("/reactivate-device-access", response_model=MorningDeviceAccessCronResponse)
def cron_reactivate_device_access(
    db: Session = Depends(get_db),
    x_cron_secret: str | None = Header(default=None, alias="X-Cron-Secret"),
) -> MorningDeviceAccessCronResponse:
    """
    Morning recovery: Group 1 for members currently marked deactivated who have
    effective membership today (Asia/Kolkata). Does not deactivate.

    Intended schedule: daily 07:00 Asia/Kolkata (01:30 UTC). See ``docs/device-access-cron-jobs.md``.
    Auth: header ``X-Cron-Secret`` must match ``CRON_SECRET``.
    """
    _require_cron_secret(x_cron_secret)
    result = SubscriptionService(db).run_morning_device_access_reactivation()
    return MorningDeviceAccessCronResponse(
        message="Morning device access reactivation sweep completed",
        run_date=str(result["run_date"]),
        members_candidates=int(result["members_candidates"]),
        members_device_synced=int(result["members_device_synced"]),
        members_disabled_on_device=int(result["members_disabled_on_device"]),
        members_still_enabled_on_device=int(result["members_still_enabled_on_device"]),
    )
