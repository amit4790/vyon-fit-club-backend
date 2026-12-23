"""
ZKTeco PUSH Protocol Device Service

Implements the official ZKTeco iClock/ADMS PUSH protocol.

Architecture Overview:
- The device initiates all communication via HTTP requests
- Device polls for commands using GET /iclock/getrequest
- Device uploads attendance data via POST /iclock/cdata
- Device acknowledges commands via POST /iclock/devicecmd
- Server maintains command queue and device registration

Protocol Documentation:
- PUSH protocol uses standard HTTP with specific endpoint conventions
- Device identifies itself via SN parameter (serial number)
- Commands use iClock protocol format (e.g., "C:ID:cmd_id:DATA UPDATE user...")
- Attendance uses ATTLOG format with tab-separated fields

Reference: ZKTeco PUSH SDK / iClock Protocol Specification

Neon-friendly notes:
- No session.refresh() after commits. INSERT ... RETURNING already populates ids
  and server defaults; refresh() only added extra SELECT round trips (and
  re-read large columns such as raw_payload). Device routes open their sessions
  with expire_on_commit=False so objects stay readable after commit.
- Command hints (`mark_command_queued`) are only set AFTER the row is committed,
  and `mark_empty_poll` refuses to clear a hint if a command was queued while
  the poll was querying (queue-version check). Together these stop the
  "command waits out the whole skip window" races.
"""

import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from sqlalchemy import desc

from models import PushDevice, DeviceCommand, CommandStatus, DeviceAttendanceLog
from core.config import settings

logger = logging.getLogger(__name__)

# Commands left EXECUTING without an ACK for this long are handed out again.
STALE_EXECUTING_AFTER = timedelta(minutes=2)


class _DevicePollCache:
    """
    Process-local cache so frequent ZKTeco polls do not keep Neon awake.

    Single Render instance assumed - this cache is not shared across workers.
    All methods are thread-safe (device routes run in FastAPI's threadpool).

    - empty_until: after a poll finds no pending commands, skip DB until this time
    - pending_hint: serials known to have (or just received) queued commands
    - queue_version: per-serial counter bumped on every committed queue; lets an
      in-flight poll detect that a command arrived while it was querying
    - last_seen_written_at: when we last successfully persisted last_seen
    - last_contact: when the device last called ANY endpoint (memory only; use
      this for live online/offline status instead of the DB last_seen column)
    - device_metadata: last successfully persisted identity fields per serial
    """

    _PERSISTED_META_KEYS = ("platform", "firmware_version", "device_type", "device_name")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._empty_until: dict[str, datetime] = {}
        self._pending_hint: set[str] = set()
        self._queue_version: dict[str, int] = {}
        self._last_seen_written_at: dict[str, datetime] = {}
        self._last_contact: dict[str, datetime] = {}
        self._device_metadata: dict[str, dict[str, str | None]] = {}

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @classmethod
    def persisted_meta_from_info(cls, device_info: Optional[Dict[str, Any]]) -> dict[str, str | None]:
        if not device_info:
            return {}
        return {
            key: device_info[key]
            for key in cls._PERSISTED_META_KEYS
            if key in device_info and device_info[key] is not None
        }

    @classmethod
    def persisted_meta_from_device(cls, device: "PushDevice") -> dict[str, str | None]:
        return {
            "platform": device.platform,
            "firmware_version": device.firmware_version,
            "device_type": device.device_type,
            "device_name": device.device_name,
        }

    # -- command queue hints -------------------------------------------------

    def mark_command_queued(self, serial_number: str) -> None:
        """
        Call only AFTER the DeviceCommand row has been committed.

        Sets the pending hint, clears any empty-poll skip window and bumps the
        queue version so a poll that was already in flight cannot overwrite the
        hint with an empty-poll skip.
        """
        key = serial_number.strip()
        with self._lock:
            self._pending_hint.add(key)
            self._empty_until.pop(key, None)
            self._queue_version[key] = self._queue_version.get(key, 0) + 1

    def queue_version(self, serial_number: str) -> int:
        """Read BEFORE opening a DB session, pass to mark_empty_poll afterwards."""
        with self._lock:
            return self._queue_version.get(serial_number.strip(), 0)

    def mark_empty_poll(
        self,
        serial_number: str,
        *,
        skip_seconds: int,
        seen_version: Optional[int] = None,
    ) -> None:
        key = serial_number.strip()
        with self._lock:
            if seen_version is not None and self._queue_version.get(key, 0) != seen_version:
                # A command was committed while this poll was querying, so the
                # "no commands" result is stale. Keep the hint; next poll hits the DB.
                return
            self._pending_hint.discard(key)
            if skip_seconds <= 0:
                self._empty_until.pop(key, None)
                return
            self._empty_until[key] = self._now() + timedelta(seconds=skip_seconds)

    def should_skip_empty_poll_db(self, serial_number: str) -> bool:
        key = serial_number.strip()
        with self._lock:
            if key in self._pending_hint:
                return False
            until = self._empty_until.get(key)
            if until is None:
                return False
            if self._now() >= until:
                self._empty_until.pop(key, None)
                return False
            return True

    # -- contact tracking (memory only, never touches the DB) ---------------

    def note_contact(self, serial_number: str) -> None:
        with self._lock:
            self._last_contact[serial_number.strip()] = self._now()

    def last_contact(self, serial_number: str) -> Optional[datetime]:
        with self._lock:
            return self._last_contact.get(serial_number.strip())

    # -- presence write throttle --------------------------------------------

    def is_within_last_seen_interval(self, serial_number: str, *, interval_seconds: int) -> bool:
        key = serial_number.strip()
        with self._lock:
            previous = self._last_seen_written_at.get(key)
            if previous is None:
                return False
            return (self._now() - previous) < timedelta(seconds=max(interval_seconds, 1))

    def needs_last_seen_write(self, serial_number: str, *, interval_seconds: int) -> bool:
        """Peek only - does not mutate cache. Safe to call before a DB commit."""
        return not self.is_within_last_seen_interval(
            serial_number,
            interval_seconds=interval_seconds,
        )

    def can_skip_heartbeat_db(
        self,
        serial_number: str,
        device_info: Optional[Dict[str, Any]],
        *,
        interval_seconds: int,
    ) -> bool:
        """
        True when Neon must not be opened for this heartbeat.

        Requires a prior successful persist for this SN, an unexpired last_seen
        throttle window, and no change to persisted identity metadata.
        Transient query params (options/pushver/language) are ignored.
        """
        key = serial_number.strip()
        incoming = self.persisted_meta_from_info(device_info)
        with self._lock:
            previous = self._last_seen_written_at.get(key)
            if previous is None:
                return False
            if (self._now() - previous) >= timedelta(seconds=max(interval_seconds, 1)):
                return False
            if key not in self._device_metadata:
                return False
            cached = self._device_metadata[key]
            for meta_key, value in incoming.items():
                if cached.get(meta_key) != value:
                    return False
            return True

    def note_device_persisted(
        self,
        serial_number: str,
        metadata: Optional[Dict[str, str | None]] = None,
    ) -> None:
        """Record a successful DB persist. Call only after commit succeeds."""
        key = serial_number.strip()
        with self._lock:
            self._last_seen_written_at[key] = self._now()
            if metadata is not None:
                merged = dict(self._device_metadata.get(key, {}))
                merged.update(metadata)
                self._device_metadata[key] = merged

    def clear_last_seen_stamp(self, serial_number: str) -> None:
        """Test helper / recovery: allow last_seen write to be retried."""
        key = serial_number.strip()
        with self._lock:
            self._last_seen_written_at.pop(key, None)


device_poll_cache = _DevicePollCache()


class PushDeviceService:
    """Service for managing ZKTeco PUSH protocol devices."""

    def __init__(self, db: Session):
        self.db = db
        # Set by get_pending_command when it finds nothing to send: True if some
        # command for the device is still EXECUTING (dispatched, ACK not seen yet).
        # The route uses it to pick a short empty-poll window so a lost ACK is
        # reclaimed in minutes instead of waiting out the full skip window.
        self.has_executing_outstanding: bool = False

    def register_or_update_device(
        self,
        serial_number: str,
        device_info: Optional[Dict[str, Any]] = None,
        *,
        force_touch: bool = False,
    ) -> PushDevice:
        """
        Register a new device or (throttled) update last_seen.

        Existing devices only persist last_seen when force_touch is True or the
        write interval has elapsed. In-memory throttle stamps update only after
        a successful commit so failed writes remain retryable.
        """
        device = self.db.query(PushDevice).filter(
            PushDevice.serial_number == serial_number
        ).first()

        write_interval = settings.device_presence_write_interval_seconds

        if device:
            should_touch = force_touch or device_poll_cache.needs_last_seen_write(
                serial_number,
                interval_seconds=write_interval,
            )
            metadata_changed = False
            if device_info:
                if "platform" in device_info and device.platform != device_info["platform"]:
                    device.platform = device_info["platform"]
                    metadata_changed = True
                if (
                    "firmware_version" in device_info
                    and device.firmware_version != device_info["firmware_version"]
                ):
                    device.firmware_version = device_info["firmware_version"]
                    metadata_changed = True
                if "device_type" in device_info and device.device_type != device_info["device_type"]:
                    device.device_type = device_info["device_type"]
                    metadata_changed = True
                if "device_name" in device_info and device.device_name != device_info["device_name"]:
                    device.device_name = device_info["device_name"]
                    metadata_changed = True

            if should_touch or metadata_changed:
                now = datetime.now(timezone.utc)
                device.last_seen = now
                # Snapshot BEFORE commit: attributes may be expired afterwards and
                # reading them would cost an extra SELECT.
                meta = _DevicePollCache.persisted_meta_from_device(device)
                try:
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    raise
                device_poll_cache.note_device_persisted(serial_number, meta)
                logger.debug(
                    f"Device presence persisted: {serial_number}",
                    extra={
                        "device_serial": serial_number,
                        "last_seen": now.isoformat(),
                        "metadata_changed": metadata_changed,
                    },
                )
            return device

        device = PushDevice(
            serial_number=serial_number,
            device_name=device_info.get("device_name") if device_info else None,
            platform=device_info.get("platform") if device_info else None,
            firmware_version=device_info.get("firmware_version") if device_info else None,
            device_type=device_info.get("device_type") if device_info else None,
            registration_payload=str(device_info) if device_info else None,
        )
        self.db.add(device)
        meta = _DevicePollCache.persisted_meta_from_device(device)
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        device_poll_cache.note_device_persisted(serial_number, meta)
        logger.info(
            f"Device registered: {serial_number}",
            extra={"device_serial": serial_number, "device_info": device_info},
        )
        return device

    def get_pending_command(self, device_serial: str) -> Optional[DeviceCommand]:
        """
        Retrieve the next pending command for the device.

        Called when device polls GET /iclock/getrequest.

        Args:
            device_serial: Device serial number

        Returns:
            Next pending DeviceCommand or None if queue is empty
        """
        self.has_executing_outstanding = False

        # Reclaim commands left EXECUTING without an ACK (deploy/probe/timeout).
        stale_before = datetime.now(timezone.utc) - STALE_EXECUTING_AFTER
        (
            self.db.query(DeviceCommand)
            .filter(
                DeviceCommand.device_serial == device_serial,
                DeviceCommand.status == CommandStatus.EXECUTING,
                DeviceCommand.executed_at.isnot(None),
                DeviceCommand.executed_at < stale_before,
            )
            .update(
                {
                    DeviceCommand.status: CommandStatus.PENDING,
                    DeviceCommand.executed_at: None,
                },
                synchronize_session=False,
            )
        )

        command = self.db.query(DeviceCommand).filter(
            DeviceCommand.device_serial == device_serial,
            DeviceCommand.status == CommandStatus.PENDING
        ).order_by(DeviceCommand.created_at).first()

        if command:
            # Snapshot for logging before commit (attributes may expire on commit).
            cmd_id = command.command_id
            cmd_text = command.command

            # Mark as executing
            command.status = CommandStatus.EXECUTING
            command.executed_at = datetime.now(timezone.utc)
            self.db.commit()

            logger.info(
                f"Command dispatched: {cmd_id} to device {device_serial}",
                extra={
                    "device_serial": device_serial,
                    "command_id": cmd_id,
                    "command": cmd_text,
                }
            )
            return command

        # Nothing to send. Is something still awaiting its ACK? (one cheap
        # indexed query, only reached on polls that actually hit the DB)
        self.has_executing_outstanding = (
            self.db.query(DeviceCommand.id)
            .filter(
                DeviceCommand.device_serial == device_serial,
                DeviceCommand.status == CommandStatus.EXECUTING,
            )
            .first()
            is not None
        )
        return None

    def acknowledge_command(
        self,
        command_id: str,
        device_serial: str,
        response_data: str,
        success: bool
    ) -> Optional[DeviceCommand]:
        """
        Process command acknowledgment from device.

        Called when device posts to POST /iclock/devicecmd.

        Args:
            command_id: Command identifier
            device_serial: Device serial number
            response_data: Raw response from device
            success: Whether command executed successfully

        Returns:
            Updated DeviceCommand or None if not found
        """
        command = self.db.query(DeviceCommand).filter(
            DeviceCommand.command_id == command_id,
            DeviceCommand.device_serial == device_serial
        ).first()

        if not command:
            logger.warning(
                f"Command acknowledgment for unknown command: {command_id}",
                extra={
                    "command_id": command_id,
                    "device_serial": device_serial
                }
            )
            return None

        final_status = CommandStatus.COMPLETED if success else CommandStatus.FAILED
        command.response = response_data
        command.status = final_status
        command.completed_at = datetime.now(timezone.utc)

        if not success:
            command.error_message = response_data

        self._apply_member_sync_status_from_ack(command, success=success)

        self.db.commit()

        logger.info(
            f"Command acknowledged: {command_id} - {'SUCCESS' if success else 'FAILED'}",
            extra={
                "device_serial": device_serial,
                "command_id": command_id,
                "status": final_status.value,
                "response": response_data
            }
        )

        return command

    def _apply_member_sync_status_from_ack(self, command: DeviceCommand, *, success: bool) -> None:
        """Mark member synced only after a successful USER/USERINFO device ACK."""
        from models import Member

        raw_command = command.command or ""
        upper = raw_command.upper()
        if "DELETE" in upper:
            return
        if "USERINFO" not in upper and not re.search(r"\bDATA\s+USER\b", upper):
            return

        pin_match = re.search(r"PIN=(\d+)", raw_command, re.IGNORECASE)
        if not pin_match:
            return

        member = self.db.query(Member).filter(Member.id == int(pin_match.group(1))).first()
        if not member:
            return

        if success:
            member.device_sync_status = "synced"
            member.last_device_sync_at = datetime.now(timezone.utc)
            grp_match = re.search(r"\bGrp=(\d+)", raw_command, re.IGNORECASE)
            if grp_match:
                grp = int(grp_match.group(1))
                member.device_access_grp = grp
                if grp == settings.device_access_group_denied:
                    member.device_access_enabled = False
                elif (
                    grp == settings.device_access_group_active
                    and re.search(r"\bPri=0\b", raw_command, re.IGNORECASE)
                ):
                    member.device_access_enabled = True
        else:
            member.device_sync_status = "failed"

    @staticmethod
    def _mark_member_sync_pending(member: Any) -> None:
        member.device_sync_status = "pending"
        member.last_device_sync_at = None

    def _member_access_active_on_device(self, member_id: int) -> bool:
        """True when member has active non-expired membership (Grp=1); else Grp=2 deny schedule."""
        from core.membership_business_date import membership_business_today
        from repositories.subscription_repository import SubscriptionRepository

        return SubscriptionRepository(self.db).member_has_active_membership(
            member_id, membership_business_today()
        )

    def queue_command(
        self,
        device_serial: str,
        command_id: str,
        command: str,
        max_retries: int = 3,
        *,
        commit: bool = True,
    ) -> DeviceCommand:
        """
        Queue a new command for the device.

        Args:
            device_serial: Target device serial number
            command_id: Unique command identifier
            command: Command string in iClock format
            max_retries: Maximum retry attempts
            commit: When False, only stage the row (for bulk queue). The CALLER
                must then call device_poll_cache.mark_command_queued(serial)
                after its own commit; marking before the commit would let a
                concurrent poll see nothing, then wipe the hint.

        Returns:
            Created DeviceCommand instance
        """
        device_command = DeviceCommand(
            command_id=command_id,
            device_serial=device_serial,
            command=command,
            status=CommandStatus.PENDING,
            max_retries=max_retries
        )
        self.db.add(device_command)
        if commit:
            self.db.commit()
            # Only after a successful commit is the command visible to pollers.
            device_poll_cache.mark_command_queued(device_serial)
        else:
            self.db.flush()

        logger.info(
            f"Command queued: {command_id} for device {device_serial}",
            extra={
                "device_serial": device_serial,
                "command_id": command_id,
                "command": command
            }
        )

        return device_command

    def log_attendance_upload(
        self,
        device_serial: str,
        raw_payload: str,
        content_type: Optional[str] = None,
        content_length: Optional[int] = None
    ) -> Optional[DeviceAttendanceLog]:
        """Log raw ATTLOG upload. Prefer log_device_table_upload for multi-table support."""
        return self.log_device_table_upload(
            device_serial=device_serial,
            raw_payload=raw_payload,
            table_name="ATTLOG",
            content_type=content_type,
            content_length=content_length,
        )

    def log_device_table_upload(
        self,
        device_serial: str,
        raw_payload: str,
        table_name: Optional[str] = None,
        content_type: Optional[str] = None,
        content_length: Optional[int] = None
    ) -> Optional[DeviceAttendanceLog]:
        """
        Log raw device table upload when persistence is enabled for that table.

        Called when device posts to POST /iclock/cdata.

        Skips Neon writes for:
        - blank/whitespace bodies (common empty OPERLOG/ATTLOG uploads)
        - tables not in ``settings.device_persist_cdata_tables`` (default: ATTLOG only;
          OPERLOG/BIODATA are ack'd without insert)

        Emptiness is detected with ``not raw_payload.strip()`` only - never with
        ``record_count == 0`` alone. Bare ATTLOG lines without an ``ATTLOG:``
        prefix can under-count depending on the counter, but still contain punches.

        Note: no refresh() after the commit. The INSERT ... RETURNING already
        populated id / uploaded_at / created_at. Use a session created with
        expire_on_commit=False (as the device routes do) so the returned object
        stays readable without an extra SELECT.
        """
        normalized_table = (table_name or "").strip().upper()
        record_count = self._count_table_records(raw_payload, normalized_table)
        persist_tables = settings.device_persist_cdata_table_set

        # Skip persistence only for blank payloads. Do not use record_count alone -
        # ATTLOG rows may omit the "ATTLOG:" prefix and still contain punches.
        if not raw_payload.strip():
            logger.info(
                f"Device table upload skipped (empty): table={normalized_table or 'UNKNOWN'} "
                f"from device {device_serial}",
                extra={
                    "device_serial": device_serial,
                    "table": normalized_table or None,
                    "record_count": 0,
                    "payload_size": len(raw_payload),
                },
            )
            return None

        if not normalized_table or normalized_table not in persist_tables:
            logger.info(
                f"Device table upload skipped (not persisted): table={normalized_table or 'UNKNOWN'} "
                f"from device {device_serial}",
                extra={
                    "device_serial": device_serial,
                    "table": normalized_table or None,
                    "record_count": record_count,
                    "payload_size": len(raw_payload),
                    "persist_tables": sorted(persist_tables),
                },
            )
            return None

        attendance_log = DeviceAttendanceLog(
            device_serial=device_serial,
            raw_payload=raw_payload,
            content_type=content_type,
            content_length=content_length,
            record_count=record_count
        )
        self.db.add(attendance_log)
        self.db.commit()

        log_message = (
            f"Device table uploaded: table={normalized_table or 'UNKNOWN'} "
            f"records={record_count} from device {device_serial}"
        )
        log_extra = {
            "device_serial": device_serial,
            "table": normalized_table or None,
            "record_count": record_count,
            "payload_size": len(raw_payload),
        }
        if settings.device_push_log_raw:
            log_extra["raw_payload"] = raw_payload

        logger.info(log_message, extra=log_extra)
        return attendance_log

    @staticmethod
    def _count_table_records(raw_payload: str, table_name: str) -> int:
        """Best-effort record count for known ADMS table payloads."""
        if not raw_payload.strip():
            return 0

        if table_name == "ATTLOG":
            # Devices may send "ATTLOG:pin\t..." or bare "pin\t..." lines.
            prefixed = raw_payload.count("\nATTLOG:") + (
                1 if raw_payload.lstrip().startswith("ATTLOG:") else 0
            )
            if prefixed:
                return prefixed
            return sum(1 for line in raw_payload.splitlines() if line.strip())

        if table_name == "USERINFO":
            # USERINFO rows are typically newline-separated; count non-empty lines.
            return sum(1 for line in raw_payload.splitlines() if line.strip())

        if table_name in {"BIODATA", "OPERLOG"}:
            prefix = f"{table_name}:"
            return raw_payload.count(f"\n{prefix}") + (1 if raw_payload.startswith(prefix) else 0)

        return sum(1 for line in raw_payload.splitlines() if line.strip())

    def get_device(self, serial_number: str) -> Optional[PushDevice]:
        """Get device by serial number."""
        return self.db.query(PushDevice).filter(
            PushDevice.serial_number == serial_number
        ).first()

    def get_all_devices(self) -> List[PushDevice]:
        """Get all registered devices."""
        return self.db.query(PushDevice).order_by(desc(PushDevice.last_seen)).all()

    def get_device_commands(
        self,
        device_serial: str,
        status: Optional[CommandStatus] = None,
        limit: int = 50
    ) -> List[DeviceCommand]:
        """Get commands for a device, optionally filtered by status."""
        query = self.db.query(DeviceCommand).filter(
            DeviceCommand.device_serial == device_serial
        )

        if status:
            query = query.filter(DeviceCommand.status == status)

        return query.order_by(desc(DeviceCommand.created_at)).limit(limit).all()

    def get_unprocessed_attendance(self, limit: int = 100) -> List[DeviceAttendanceLog]:
        """Get unprocessed attendance logs for parsing."""
        return self.db.query(DeviceAttendanceLog).filter(
            DeviceAttendanceLog.is_processed == False
        ).order_by(DeviceAttendanceLog.uploaded_at).limit(limit).all()

    def _active_device_serials(self) -> List[str]:
        """
        Serial numbers of active devices, as plain strings.

        Selecting only the column (instead of PushDevice objects) means nothing
        can be expired by a later commit, so looping over the result never
        triggers per-device reload SELECTs, and large columns such as
        registration_payload are not loaded.
        """
        rows = self.db.query(PushDevice.serial_number).filter(
            PushDevice.is_active == True
        ).all()
        excluded = settings.device_push_exclude_serial_set
        return [row[0] for row in rows if row[0] not in excluded]

    def _commit_and_mark(self, serials: List[str]) -> None:
        """One commit for all staged commands, then hint the pollers (post-commit)."""
        try:
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        for serial in serials:
            device_poll_cache.mark_command_queued(serial)

    def sync_member_to_devices(
        self,
        member_id: int,
        member_name: str,
        card_number: Optional[str] = None,
        *,
        privilege: int = 0,
    ) -> List[DeviceCommand]:
        """
        Queue user add/update commands for all active PUSH devices.

        Called when a member is created or updated in VYON.
        Device PIN is the VYON member.id.
        privilege: 0 = normal (face/access enabled), 1 = inactive (access disabled).

        All commands (and the member's pending flag) are committed once.
        """
        from core.device_pins import DEVICE_PRIVILEGE_INACTIVE, DEVICE_PRIVILEGE_NORMAL

        if privilege not in {DEVICE_PRIVILEGE_NORMAL, DEVICE_PRIVILEGE_INACTIVE}:
            privilege = DEVICE_PRIVILEGE_NORMAL

        serials = self._active_device_serials()
        if not serials:
            logger.warning(
                "No active PUSH devices found for member sync",
                extra={"member_id": member_id}
            )
            return []

        commands: List[DeviceCommand] = []
        for index, serial in enumerate(serials):
            command_id = self._next_command_id(member_id=member_id, salt=index)
            command_str = UserSyncCommand.build_update_user_command(
                command_id=command_id,
                pin=str(member_id),
                username=member_name,
                privilege=privilege,
                password="",
                card=card_number or "",
            )
            commands.append(
                self.queue_command(
                    device_serial=serial,
                    command_id=str(command_id),
                    command=command_str,
                    max_retries=3,
                    commit=False,
                )
            )
            logger.info(
                f"Queued user sync command for member {member_id} to device {serial}",
                extra={
                    "member_id": member_id,
                    "device_serial": serial,
                    "command_id": command_id,
                    "privilege": privilege,
                },
            )

        from models import Member

        member = self.db.query(Member).filter(Member.id == member_id).first()
        if member:
            self._mark_member_sync_pending(member)
        self._commit_and_mark(serials)
        return commands

    def set_member_access_on_devices(
        self,
        member_id: int,
        member_name: str,
        *,
        enabled: bool,
    ) -> List[DeviceCommand]:
        """
        Enable or disable a member's device access without deleting biometrics.

        Uses DATA UPDATE USERINFO with Pri=0 and Grp=1 (active) or Grp=2 (denied
        schedule). Face templates remain on the device so renewing can re-enable quickly.
        """
        serials = self._active_device_serials()
        if not serials:
            logger.warning(
                "No active PUSH devices found for member access update",
                extra={"member_id": member_id, "enabled": enabled},
            )
            return []

        from core.push_device_registration import serials_eligible_for_member_access_command
        from models import Member

        grp = (
            settings.device_access_group_active
            if enabled
            else settings.device_access_group_denied
        )
        target_serials = serials_eligible_for_member_access_command(
            self.db,
            member_pin=member_id,
            device_serials=serials,
            access_grp=grp,
        )
        if not target_serials:
            logger.info(
                "Skipped member access queue — no eligible PUSH serials "
                "(registration, pending USER, or in-flight Grp)",
                extra={"member_id": member_id, "enabled": enabled, "access_grp": grp},
            )
            return []

        member_row = (
            self.db.query(Member).filter(Member.id == member_id).first()
        )
        card = (
            (member_row.device_card or "").strip()
            if member_row and member_row.device_card
            else None
        )

        commands: List[DeviceCommand] = []
        for index, serial in enumerate(target_serials):
            command_id = self._next_command_id(member_id=member_id, salt=index + 900)
            command_str = UserSyncCommand.build_member_access_userinfo_command(
                command_id=command_id,
                pin=str(member_id),
                name=member_name,
                access_active=enabled,
                card=card,
            )
            commands.append(
                self.queue_command(
                    device_serial=serial,
                    command_id=str(command_id),
                    command=command_str,
                    max_retries=3,
                    commit=False,
                )
            )
            logger.info(
                f"Queued member access {'enable' if enabled else 'disable'} "
                f"for member {member_id} on {serial} (Grp={grp})",
                extra={
                    "member_id": member_id,
                    "device_serial": serial,
                    "enabled": enabled,
                    "grp": grp,
                    "command_id": command_id,
                },
            )

        if member_row and commands:
            self._mark_member_sync_pending(member_row)
        if commands:
            self._commit_and_mark(target_serials)
        return commands

    def sync_trainer_to_devices(
        self, trainer_id: int, trainer_name: str
    ) -> tuple[List[DeviceCommand], int]:
        """Queue USERINFO for a trainer using PIN = 50000 + trainer_id.

        Returns (queued commands, per-device failure count). Each device is
        committed independently so one bad serial does not roll back others.
        """
        from core.device_pins import trainer_pin

        serials = self._active_device_serials()
        if not serials:
            logger.warning(
                "No active PUSH devices found for trainer sync",
                extra={"trainer_id": trainer_id},
            )
            return [], 0

        pin = trainer_pin(trainer_id)
        commands: List[DeviceCommand] = []
        device_failures = 0
        for index, serial in enumerate(serials):
            try:
                command_id = self._next_command_id(member_id=pin, salt=index + 700)
                command_str = UserSyncCommand.build_update_userinfo_command(
                    command_id=command_id,
                    pin=str(pin),
                    name=trainer_name,
                    privilege=0,
                )
                commands.append(
                    self.queue_command(
                        device_serial=serial,
                        command_id=str(command_id),
                        command=command_str,
                        max_retries=3,
                        commit=True,
                    )
                )
                logger.info(
                    f"Queued trainer sync command for trainer {trainer_id} pin={pin}",
                    extra={
                        "trainer_id": trainer_id,
                        "pin": pin,
                        "device_serial": serial,
                        "command_id": command_id,
                    },
                )
            except Exception:
                self.db.rollback()
                device_failures += 1
                logger.exception(
                    "Failed to queue trainer sync for device",
                    extra={
                        "trainer_id": trainer_id,
                        "pin": pin,
                        "device_serial": serial,
                    },
                )
        return commands, device_failures

    def remove_trainer_from_devices(self, trainer_id: int) -> List[DeviceCommand]:
        """Queue DELETE USERINFO for a trainer PIN."""
        from core.device_pins import trainer_pin

        serials = self._active_device_serials()
        if not serials:
            return []

        pin = trainer_pin(trainer_id)
        commands: List[DeviceCommand] = []
        for index, serial in enumerate(serials):
            command_id = self._next_command_id(member_id=pin, salt=index + 800)
            command_str = UserSyncCommand.build_delete_user_command(
                command_id=command_id,
                pin=str(pin),
            )
            commands.append(
                self.queue_command(
                    device_serial=serial,
                    command_id=str(command_id),
                    command=command_str,
                    max_retries=3,
                    commit=False,
                )
            )
        self._commit_and_mark(serials)
        return commands

    def remove_member_from_devices(self, member_id: int) -> List[DeviceCommand]:
        """
        Queue user delete commands for all active PUSH devices.

        Called when a member is deleted in VYON.
        Device PIN is the VYON member.id.
        """
        serials = self._active_device_serials()
        if not serials:
            logger.warning(
                "No active PUSH devices found for member delete sync",
                extra={"member_id": member_id},
            )
            return []

        commands: List[DeviceCommand] = []
        for index, serial in enumerate(serials):
            command_id = self._next_command_id(member_id=member_id, salt=index + 500)
            command_str = UserSyncCommand.build_delete_user_command(
                command_id=command_id,
                pin=str(member_id),
            )
            commands.append(
                self.queue_command(
                    device_serial=serial,
                    command_id=str(command_id),
                    command=command_str,
                    max_retries=3,
                    commit=False,
                )
            )
            logger.info(
                f"Queued user delete command for member {member_id} to device {serial}",
                extra={
                    "member_id": member_id,
                    "device_serial": serial,
                    "command_id": command_id,
                },
            )

        self._commit_and_mark(serials)
        return commands

    def resync_all_members_to_device(self, device_sn: str) -> dict[str, Any]:
        """
        Bulk re-sync all active members to a specific PUSH device.

        Queues DATA UPDATE USERINFO for each member (and BIOPHOTO when available),
        sequentially with status=PENDING.
        """
        from models import Member

        device = self.get_device(device_sn)
        if not device or not device.is_active:
            raise DeviceNotRegisteredError(f"Device not found or inactive: {device_sn}")

        # Read once: attributes may expire on commit.
        device_serial = device.serial_number

        members = (
            self.db.query(Member)
            .filter(
                Member.deleted_at.is_(None),
                Member.status == "active",
            )
            .order_by(Member.id.asc())
            .all()
        )

        queued: List[DeviceCommand] = []
        try:
            for index, member in enumerate(members):
                queued.extend(
                    self._queue_member_sync_commands(
                        member=member,
                        device_serial=device_serial,
                        salt_base=index * 10,
                        commit=False,
                    )
                )
                self._mark_member_sync_pending(member)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        # Rows are committed and visible to pollers only now, so hint only now.
        if queued:
            device_poll_cache.mark_command_queued(device_serial)

        logger.info(
            "Bulk device re-sync queued",
            extra={
                "device_serial": device_sn,
                "member_count": len(members),
                "queued_commands": len(queued),
            },
        )
        return {
            "status": "success",
            "device_sn": device_sn,
            "members_synced": len(members),
            "queued_commands": len(queued),
        }

    def sync_single_member_to_device(self, user_id: int, device_sn: str) -> dict[str, Any]:
        """
        Queue USERINFO (and BIOPHOTO if present) for one member to one device.
        `user_id` is the VYON member.id used as device PIN.
        """
        from models import Member

        device = self.get_device(device_sn)
        if not device or not device.is_active:
            raise DeviceNotRegisteredError(f"Device not found or inactive: {device_sn}")

        member = (
            self.db.query(Member)
            .filter(
                Member.id == user_id,
                Member.deleted_at.is_(None),
            )
            .first()
        )
        if not member:
            raise MemberSyncNotFoundError(f"Member not found: {user_id}")

        # commit=True: each queue_command commits and marks the device itself.
        queued = self._queue_member_sync_commands(
            member=member,
            device_serial=device.serial_number,
            salt_base=user_id,
            commit=True,
        )
        self._mark_member_sync_pending(member)
        self.db.commit()

        logger.info(
            "Single member device sync queued",
            extra={
                "device_serial": device_sn,
                "member_id": user_id,
                "queued_commands": len(queued),
            },
        )
        return {
            "status": "success",
            "device_sn": device_sn,
            "user_id": user_id,
            "queued_commands": len(queued),
        }

    def _queue_member_sync_commands(
        self,
        *,
        member: Any,
        device_serial: str,
        salt_base: int,
        commit: bool = True,
    ) -> List[DeviceCommand]:
        """
        Queue USERINFO then optional BIOPHOTO for one member, in order.

        With commit=False the rows are only staged; the caller must commit and
        then call device_poll_cache.mark_command_queued(device_serial).
        """
        commands: List[DeviceCommand] = []
        pin_secret = str(getattr(member, "pin", None) or "").strip() or None
        member_name = getattr(member, "full_name", None) or getattr(member, "name", "") or ""
        device_card = getattr(member, "device_card", None)
        card = device_card.strip() if isinstance(device_card, str) and device_card.strip() else None

        userinfo_cmd_id = self._next_command_id(member_id=member.id, salt=salt_base)
        access_active = self._member_access_active_on_device(int(member.id))
        userinfo_command = UserSyncCommand.build_member_access_userinfo_command(
            command_id=userinfo_cmd_id,
            pin=str(member.id),
            name=member_name,
            access_active=access_active,
            card=card,
            password=pin_secret,
        )
        commands.append(
            self.queue_command(
                device_serial=device_serial,
                command_id=str(userinfo_cmd_id),
                command=userinfo_command,
                max_retries=3,
                commit=commit,
            )
        )

        biophoto_content = (
            getattr(member, "biophoto_content", None)
            or getattr(member, "biophoto_template", None)
            or getattr(member, "face_template", None)
        )
        biophoto_type = getattr(member, "biophoto_type", None)
        if biophoto_content:
            biophoto_cmd_id = self._next_command_id(member_id=member.id, salt=salt_base + 1)
            biophoto_command = UserSyncCommand.build_update_biophoto_command(
                command_id=biophoto_cmd_id,
                pin=str(member.id),
                content=str(biophoto_content),
                photo_type=int(biophoto_type) if biophoto_type is not None else 9,
            )
            commands.append(
                self.queue_command(
                    device_serial=device_serial,
                    command_id=str(biophoto_cmd_id),
                    command=biophoto_command,
                    max_retries=3,
                    commit=commit,
                )
            )

        return commands

    def _next_command_id(self, *, member_id: int = 0, salt: int = 0) -> int:
        """
        Allocate a unique integer command ID within the 32-bit signed range.

        Older formula ``(ms % 2e9) + member_id*17 + salt`` was deterministic and
        collided with historical ``device_commands.command_id`` rows (same-ms
        retries, and after the ms window wrapped). Prefer high-entropy IDs and
        verify against both the DB and unflushed session rows.
        """
        for _ in range(16):
            candidate = self._generate_command_id(member_id=member_id, salt=salt)
            cid = str(candidate)
            if any(
                isinstance(obj, DeviceCommand) and obj.command_id == cid
                for obj in self.db.new
            ):
                continue
            exists = (
                self.db.query(DeviceCommand.command_id)
                .filter(DeviceCommand.command_id == cid)
                .first()
            )
            if exists is None:
                return candidate
        raise RuntimeError("Unable to allocate unique device_commands.command_id")

    @staticmethod
    def _generate_command_id(*, member_id: int = 0, salt: int = 0) -> int:
        """High-entropy positive int for ZKTeco ``C:<id>:...`` command lines."""
        mixed = (
            time.time_ns()
            ^ ((member_id & 0xFFFF) << 16)
            ^ (salt & 0xFFFF)
            ^ secrets.randbits(31)
        ) & 0x7FFFFFFF
        return mixed % 2147483647 or 1


class DeviceNotRegisteredError(Exception):
    """Raised when a PUSH device serial is missing or inactive."""


class MemberSyncNotFoundError(Exception):
    """Raised when a member cannot be synced because it does not exist."""


# User synchronization
class UserSyncCommand:
    """
    User synchronization command builders for ZKTeco PUSH / ADMS protocol.

    Formats:
    C:<id>:DATA USER PIN=31\tName=Jasleen Kaur\tPri=0\tGroup=1
    C:<id>:DATA UPDATE USERINFO PIN=31\tName=Jasleen Kaur\tPri=0\tPasswd=
    C:<id>:DATA DELETE USERINFO PIN=31
    C:<id>:DATA UPDATE BIOPHOTO PIN=31\tType=9\tSize=...\tContent=...
    """

    @staticmethod
    def build_update_user_command(
        command_id: int,
        pin: str,
        username: str,
        privilege: int = 0,
        password: str = "",
        card: str = "",
        group: int = 1
    ) -> str:
        """
        Build DATA USER command for adding/updating user on device.

        PIN on device = VYON member.id
        """
        fields = [
            f"PIN={pin}",
            f"Name={username}",
            f"Pri={privilege}",
            f"Group={group}",
        ]
        if password:
            fields.append(f"Passwd={password}")
        if card:
            fields.append(f"Card={card}")

        return f"C:{command_id}:DATA USER {chr(9).join(fields)}"

    @staticmethod
    def build_update_userinfo_command(
        command_id: int,
        pin: str,
        name: str,
        privilege: int = 0,
        password: str | None = None,
        *,
        card: str | None = None,
        grp: int | None = None,
        tz: str | None = None,
        verify: int | None = None,
    ) -> str:
        """Build DATA UPDATE USERINFO (trainers/admins). Omits empty Passwd=."""
        fields = [
            f"PIN={pin}",
            f"Name={name}",
            f"Pri={privilege}",
        ]
        if password:
            fields.append(f"Passwd={password}")
        if card:
            fields.append(f"Card={card}")
        if grp is not None:
            fields.append(f"Grp={grp}")
        if tz:
            fields.append(f"TZ={tz}")
        if verify is not None:
            fields.append(f"Verify={verify}")
        return f"C:{command_id}:DATA UPDATE USERINFO {chr(9).join(fields)}"

    @staticmethod
    def build_member_access_userinfo_command(
        command_id: int,
        pin: str,
        name: str,
        *,
        access_active: bool,
        card: str | None = None,
        password: str | None = None,
    ) -> str:
        """
        Member door access via group time period (never Pri=1 for expiry).

        Always Pri=0 with Grp=1 (active) or Grp=2 (denied), plus configured TZ/Verify.
        """
        grp = (
            settings.device_access_group_active
            if access_active
            else settings.device_access_group_denied
        )
        return UserSyncCommand.build_update_userinfo_command(
            command_id=command_id,
            pin=pin,
            name=name,
            privilege=0,
            password=password,
            card=card,
            grp=grp,
            tz=settings.device_userinfo_tz,
            verify=settings.device_userinfo_verify,
        )

    @staticmethod
    def build_update_biophoto_command(
        command_id: int,
        pin: str,
        content: str,
        photo_type: int = 9,
    ) -> str:
        """Build DATA UPDATE BIOPHOTO command when face/photo template is available."""
        size = len(content)
        fields = [
            f"PIN={pin}",
            f"Type={photo_type}",
            f"Size={size}",
            f"Content={content}",
        ]
        return f"C:{command_id}:DATA UPDATE BIOPHOTO {chr(9).join(fields)}"

    @staticmethod
    def build_delete_user_command(command_id: int, pin: str) -> str:
        """Build DATA DELETE USERINFO command for removing user from device."""
        return f"C:{command_id}:DATA DELETE USERINFO PIN={pin}"
