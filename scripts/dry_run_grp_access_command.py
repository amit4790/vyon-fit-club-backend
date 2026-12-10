"""Print or (pilot-only) queue ZKTeco Grp=1/2 member access USERINFO commands.

Default is dry-run: prints the exact wire string with no database writes.

``--queue`` is allowed only when ``--pin`` matches ``DEVICE_ACCESS_GRP_PILOT_PIN``
(default 242) and targets ``DEVICE_ACCESS_GRP_PILOT_SERIAL`` (default TBS2254700504).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from core.config import settings
from database import SessionLocal
from models import PushDevice
from services.push_device_service import PushDeviceService, UserSyncCommand


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", required=True, help="Member device PIN (= members.id)")
    parser.add_argument(
        "--name",
        default="",
        help="Override member name for dry-run when DB row is unavailable",
    )
    parser.add_argument(
        "--card",
        default="",
        help="Optional card number for dry-run (omit to use DB device_card)",
    )
    parser.add_argument(
        "--action",
        required=True,
        choices=("deactivate", "restore"),
        help="deactivate → Grp=2; restore → Grp=1",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print wire command only (default when --queue is omitted)",
    )
    parser.add_argument(
        "--queue",
        action="store_true",
        help="Insert into device_commands (pilot PIN + serial only)",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    dry_run = not args.queue
    if args.dry_run:
        dry_run = True

    pin = str(args.pin).strip()
    access_active = args.action == "restore"
    serial = settings.device_access_grp_pilot_serial
    pilot_pin = settings.device_access_grp_pilot_pin.strip()

    db = SessionLocal()
    try:
        full_name = args.name.strip()
        card = args.card.strip() or None
        if not full_name or (card is None and not args.card):
            row = db.execute(
                text(
                    "SELECT id, full_name, device_card FROM members WHERE id = :mid"
                ),
                {"mid": int(pin)},
            ).first()
            if not row:
                if dry_run and full_name:
                    pass
                else:
                    print(f"Member not found for PIN={pin}", file=sys.stderr)
                    sys.exit(1)
            else:
                if not full_name:
                    full_name = row.full_name
                if card is None and row.device_card:
                    card = row.device_card.strip() or None
        if not full_name:
            print("Member name required (--name) when PIN is not in database", file=sys.stderr)
            sys.exit(1)
        command_id = (
            1
            if dry_run
            else PushDeviceService(db)._next_command_id(  # noqa: SLF001
                member_id=int(pin), salt=901
            )
        )
        wire = UserSyncCommand.build_member_access_userinfo_command(
            command_id=command_id,
            pin=pin,
            name=full_name,
            access_active=access_active,
            card=card,
        )

        if dry_run:
            print(wire)
            return

        if pin != pilot_pin:
            print(
                f"--queue refused: pin {pin!r} != pilot pin {pilot_pin!r}",
                file=sys.stderr,
            )
            sys.exit(2)

        device = (
            db.query(PushDevice)
            .filter(
                PushDevice.serial_number == serial,
                PushDevice.is_active == True,  # noqa: E712
            )
            .first()
        )
        if not device:
            print(f"Active device not found for serial {serial!r}", file=sys.stderr)
            sys.exit(3)

        service = PushDeviceService(db)
        service.queue_command(
            device_serial=serial,
            command_id=str(command_id),
            command=wire,
            max_retries=3,
        )
        print(f"Queued command_id={command_id} on {serial}")
        print(wire)
    finally:
        db.close()


if __name__ == "__main__":
    main()