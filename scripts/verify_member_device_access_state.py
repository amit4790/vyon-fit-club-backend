"""Read-only member + device_commands snapshot for Grp access pilot verification."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text

from core.config import settings
from database import SessionLocal


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", default=settings.device_access_grp_pilot_pin)
    parser.add_argument(
        "--serial",
        default=settings.device_access_grp_pilot_serial,
        help="push_devices.serial_number filter for command history",
    )
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()

    pin = str(args.pin).strip()
    db = SessionLocal()
    try:
        member = db.execute(
            text(
                """
                SELECT id, full_name, device_card,
                       device_access_enabled, device_access_grp,
                       device_sync_status, last_device_sync_at
                FROM members WHERE id = :mid
                """
            ),
            {"mid": int(pin)},
        ).mappings().first()
        if not member:
            print(f"No member id={pin}")
            sys.exit(1)

        print("=== Member ===")
        for key, val in member.items():
            print(f"  {key}: {val}")

        pin_needle = f"%PIN={pin}%"
        rows = db.execute(
            text(
                """
                SELECT id, command_id, status, created_at, completed_at,
                       command, response, error_message
                FROM device_commands
                WHERE device_serial = :serial
                  AND command LIKE :pin_needle
                  AND upper(command) LIKE '%USERINFO%'
                ORDER BY id DESC
                LIMIT :lim
                """
            ),
            {
                "serial": args.serial,
                "pin_needle": pin_needle,
                "lim": args.limit,
            },
        ).mappings().all()

        print(f"\n=== Recent USERINFO commands ({args.serial}, PIN={pin}) ===")
        if not rows:
            print("  (none)")
            return
        for row in rows:
            print("-" * 60)
            print(f"  id={row['id']} command_id={row['command_id']} status={row['status']}")
            print(f"  created={row['created_at']} completed={row['completed_at']}")
            print(f"  command: {row['command']}")
            if row["response"]:
                print(f"  response: {row['response']}")
            if row["error_message"]:
                print(f"  error: {row['error_message']}")
    finally:
        db.close()


if __name__ == "__main__":
    main()