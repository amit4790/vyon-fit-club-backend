"""Per-device PUSH user registration evidence from ``device_commands``."""

from __future__ import annotations

import re

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from models import DeviceCommand, CommandStatus

_DATA_USER = re.compile(r"\bDATA\s+USER\b", re.IGNORECASE)
_USERINFO_UPDATE = re.compile(r"DATA\s+UPDATE\s+USERINFO", re.IGNORECASE)
_DELETE_USERINFO = re.compile(r"DATA\s+DELETE\s+USERINFO", re.IGNORECASE)
_PIN = re.compile(r"\bPIN=(\d+)\b", re.IGNORECASE)
_GRP = re.compile(r"\bGrp=(\d+)\b", re.IGNORECASE)

_PENDING_STATUSES = (CommandStatus.PENDING, CommandStatus.EXECUTING)


def _pin_needle(member_pin: int) -> str:
    return f"%PIN={int(member_pin)}%"


def is_command_data_user_registration(command: str) -> bool:
    """True for ``DATA USER`` add/update rows, not ``DATA UPDATE USERINFO``."""
    if not command:
        return False
    if _USERINFO_UPDATE.search(command):
        return False
    return _DATA_USER.search(command) is not None


def is_member_registered_on_device(
    db: Session,
    *,
    member_pin: int,
    device_serial: str,
) -> bool:
    """
    True when a ``COMPLETED`` ``DATA USER`` exists for this PIN on this serial and
    no later ``COMPLETED`` ``DELETE USERINFO`` revoked it.

    Does not treat legacy admin ``members.device_sync_status`` or USERINFO-only
    history as registration proof.
    """
    pin_needle = _pin_needle(member_pin)
    reg_row = db.execute(
        select(DeviceCommand.id, DeviceCommand.completed_at)
        .where(
            DeviceCommand.device_serial == device_serial,
            DeviceCommand.command.ilike(pin_needle),
            DeviceCommand.status == CommandStatus.COMPLETED,
            DeviceCommand.command.ilike("%DATA USER%"),
            ~DeviceCommand.command.ilike("%UPDATE USERINFO%"),
        )
        .order_by(DeviceCommand.completed_at.desc().nullslast(), DeviceCommand.id.desc())
        .limit(1)
    ).first()
    if reg_row is None:
        return False
    reg_id, reg_completed = reg_row
    delete_filters = [
        DeviceCommand.device_serial == device_serial,
        DeviceCommand.command.ilike(pin_needle),
        DeviceCommand.command.ilike("%DELETE USERINFO%"),
        DeviceCommand.status == CommandStatus.COMPLETED,
    ]
    if reg_completed is not None:
        delete_filters.append(
            or_(
                DeviceCommand.completed_at > reg_completed,
                and_(DeviceCommand.completed_at == reg_completed, DeviceCommand.id > reg_id),
            )
        )
    else:
        delete_filters.append(DeviceCommand.id > reg_id)
    revoked = db.execute(select(DeviceCommand.id).where(*delete_filters).limit(1)).scalar_one_or_none()
    return revoked is None


def has_pending_user_registration_on_device(
    db: Session,
    *,
    member_pin: int,
    device_serial: str,
) -> bool:
    """Initial ``DATA USER`` is queued but not yet ACK'd — defer Grp-only USERINFO."""
    pin_needle = _pin_needle(member_pin)
    rows = db.execute(
        select(DeviceCommand.command)
        .where(
            DeviceCommand.device_serial == device_serial,
            DeviceCommand.command.ilike(pin_needle),
            DeviceCommand.status.in_(_PENDING_STATUSES),
        )
    ).scalars().all()
    for command in rows:
        if is_command_data_user_registration(command):
            return True
    return False


def has_equivalent_grp_command_in_flight(
    db: Session,
    *,
    member_pin: int,
    device_serial: str,
    access_grp: int,
) -> bool:
    """Pending/executing USERINFO with the same Grp for this PIN on this serial."""
    pin_needle = _pin_needle(member_pin)
    rows = db.execute(
        select(DeviceCommand.command)
        .where(
            DeviceCommand.device_serial == device_serial,
            DeviceCommand.command.ilike(pin_needle),
            DeviceCommand.command.ilike("%UPDATE USERINFO%"),
            DeviceCommand.status.in_(_PENDING_STATUSES),
        )
    ).scalars().all()
    for command in rows:
        grp_match = _GRP.search(command or "")
        if grp_match and int(grp_match.group(1)) == int(access_grp):
            return True
    return False


def serials_eligible_for_member_access_command(
    db: Session,
    *,
    member_pin: int,
    device_serials: list[str],
    access_grp: int,
) -> list[str]:
    """
    Serials where a Grp USERINFO may be queued: registered, no blocking USER
    poll, no duplicate Grp already in flight.
    """
    eligible: list[str] = []
    for serial in device_serials:
        if not is_member_registered_on_device(db, member_pin=member_pin, device_serial=serial):
            continue
        if has_pending_user_registration_on_device(db, member_pin=member_pin, device_serial=serial):
            continue
        if has_equivalent_grp_command_in_flight(
            db,
            member_pin=member_pin,
            device_serial=serial,
            access_grp=access_grp,
        ):
            continue
        eligible.append(serial)
    return eligible