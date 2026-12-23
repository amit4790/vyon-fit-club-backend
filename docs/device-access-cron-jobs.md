# Device access cron jobs (membership ↔ ZKTeco Grp)

Two internal endpoints with separate responsibilities. Both use `POST` with header `X-Cron-Secret: $CRON_SECRET`.

## Job A — Nightly expiry and deactivation

- **Path:** `POST /api/internal/cron/sync-expired-memberships`
- **Runner:** `scripts/run_expiry_sync.py` (existing Render Cron Job)
- **Suggested schedule:** nightly after business date rollover (e.g. **00:30 Asia/Kolkata** — adjust to match current Render config)
- **Behaviour:**
  1. Expire overdue subscriptions (inclusive end dates, Asia/Kolkata business date).
  2. Activate scheduled successors via existing lifecycle rules.
  3. Queue **Group 2** USERINFO for members **without** effective membership on that business date.
  4. **Never** queues Group 1.

## Job B — Morning reactivation recovery

- **Path:** `POST /api/internal/cron/reactivate-device-access`
- **Runner:** `scripts/run_morning_device_reactivation.py` (separate Render Cron Job)
- **Schedule:** **07:00 Asia/Kolkata** = **`30 1 * * *` UTC** (01:30 UTC daily)
- **Behaviour:**
  1. Select active members whose persisted device-access is **not** Group 1 but who **do** have effective membership **today** (same `member_has_active_membership` rules as elsewhere).
  2. Queue **Group 1** only for those candidates (per-device registration guards apply).
  3. Does not deactivate; does not reactivate future-dated memberships before their start date.

## Render configuration (not applied by this repo)

Add a **second** Cron Job service pointing at the backend image:

| Setting | Nightly (existing) | Morning (new) |
|---------|-------------------|---------------|
| Command | `python scripts/run_expiry_sync.py` | `python scripts/run_morning_device_reactivation.py` |
| Schedule | Existing (e.g. 00:30 IST) | `30 1 * * *` (01:30 UTC = 07:00 IST) |
| Env | `API_BASE_URL`, `CRON_SECRET` | Same |

Do not merge the two jobs into one process.

## PUSH registration guards

Group-only USERINFO commands are queued **per active device serial** only when:

- A **completed** `DATA USER` command exists for that PIN on that serial, and
- No later **completed** `DELETE USERINFO` revoked it, and
- No **pending/executing** initial `DATA USER` blocks ordering, and
- No **pending/executing** USERINFO with the same Grp already exists.

See `core/push_device_registration.py`. Members registered only via bulk USERINFO (no `DATA USER` in history) are **not** eligible until a `DATA USER` succeeds on that serial.