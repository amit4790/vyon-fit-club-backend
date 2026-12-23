"""Per-device PUSH user registration evidence from ``device_commands``."""

from __future__ import annotations

import re

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session

from models import DeviceCommand, CommandStatus

_DATA_USER = re.compile(r"\bDATA\s+USER\b", re.IGNORECASE)
_USERINFO_UPDATE = re.compile(r"DATA\s+UPDATE\s+USERINFO", re.IGNORECASE)
_DELETE_USERINFO = re.compile(r"DATA\s+DELETE\s+USERINFO", re.IGNORECASE)
_PIN = re.compile(r"\bPIN=(\d+)\b", re.IGNORECASE)
_GRP = re.compile(r"\bGrp=(\d+)\b", re.IGNORECASE)

_PENDING_STATUSES = (CommandStatus.PENDING, CommandStatus.EXECUTING)


def command_has_exact_pin(command: str | None, member_pin: int) -> bool:
    """True when ``command`` contains ``PIN=<member_pin>`` as an exact token (not a prefix)."""
    if not command:
        return False
    want = int(member_pin)
    return any(int(match.group(1)) == want for match in _PIN.finditer(command))


def _pin_sql_match(command_column, member_pin: int) -> ColumnElement:
    """
    Case-insensitive SQL pre-filter for rows that may contain this PIN.

    Follow with :func:`command_has_exact_pin` on each candidate row so PIN 42 never
    matches PIN 420.
    """
    pin = int(member_pin)
    return or_(
        command_column.ilike(f"%PIN={pin}\t%"),
        command_column.ilike(f"%PIN={pin}\n%"),
        command_column.ilike(f"%PIN={pin}\r%"),
        command_column.ilike(f"%PIN={pin} %"),
        command_column.ilike(f"%PIN={pin}"),
    )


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
    rows = db.execute(
        select(
            DeviceCommand.id,
            DeviceCommand.completed_at,
            DeviceCommand.command,
        )
        .where(
            DeviceCommand.device_serial == device_serial,
            _pin_sql_match(DeviceCommand.command, member_pin),
            DeviceCommand.status == CommandStatus.COMPLETED,
            DeviceCommand.command.ilike("%DATA USER%"),
            ~DeviceCommand.command.ilike("%UPDATE USERINFO%"),
        )
        .order_by(DeviceCommand.completed_at.desc().nullslast(), DeviceCommand.id.desc())
    ).all()
    reg_row = None
    for row in rows:
        if command_has_exact_pin(row.command, member_pin):
            reg_row = row
            break
    if reg_row is None:
        return False
    reg_id, reg_completed, _ = reg_row
    delete_rows = db.execute(
        select(DeviceCommand.id, DeviceCommand.completed_at, DeviceCommand.command)
        .where(
            DeviceCommand.device_serial == device_serial,
            _pin_sql_match(DeviceCommand.command, member_pin),
            DeviceCommand.command.ilike("%DELETE USERINFO%"),
            DeviceCommand.status == CommandStatus.COMPLETED,
        )
    ).all()
    for del_id, del_completed, del_command in delete_rows:
        if not command_has_exact_pin(del_command, member_pin):
            continue
        if reg_completed is not None:
            if del_completed is None:
                if del_id > reg_id:
                    return False
                continue
            if del_completed > reg_completed:
                return False
            if del_completed == reg_completed and del_id > reg_id:
                return False
        elif del_id > reg_id:
            return False
    return True


def has_pending_user_registration_on_device(
    db: Session,
    *,
    member_pin: int,
    device_serial: str,
) -> bool:
    """Initial ``DATA USER`` is queued but not yet ACK'd — defer Grp-only USERINFO."""
    rows = db.execute(
        select(DeviceCommand.command)
        .where(
            DeviceCommand.device_serial == device_serial,
            _pin_sql_match(DeviceCommand.command, member_pin),
            DeviceCommand.status.in_(_PENDING_STATUSES),
        )
    ).scalars().all()
    for command in rows:
        if not command_has_exact_pin(command, member_pin):
            continue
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
    rows = db.execute(
        select(DeviceCommand.command)
        .where(
            DeviceCommand.device_serial == device_serial,
            _pin_sql_match(DeviceCommand.command, member_pin),
            DeviceCommand.command.ilike("%UPDATE USERINFO%"),
            DeviceCommand.status.in_(_PENDING_STATUSES),
        )
    ).scalars().all()
    for command in rows:
        if not command_has_exact_pin(command, member_pin):
            continue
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