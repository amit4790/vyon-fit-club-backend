# Device access cron jobs (membership ↔ ZKTeco Grp)

Two internal API endpoints with separate responsibilities. Both use `POST` with header `X-Cron-Secret: $CRON_SECRET`.

**Deployment:** one Render Cron Job service, one runner script, one set of env vars (`API_BASE_URL`, `CRON_SECRET`). Schedule that same job **twice daily** with different commands (mode argument only).

## Runner

`scripts/run_expiry_sync.py` — requires an explicit execution mode (no default):

| Execution | Command | What it POSTs |
|-----------|---------|---------------|
| **Night** | `python scripts/run_expiry_sync.py night` | `sync-expired-memberships`, then `purge-attendance` |
| **Morning** | `python scripts/run_expiry_sync.py morning` | `reactivate-device-access` only |

Invalid or missing mode exits non-zero without calling the API.

## Job A — Night: expiry and deactivation

- **Path:** `POST /api/internal/cron/sync-expired-memberships` (via `night` mode, first step)
- **Schedule:** existing nightly Render schedule (unchanged — e.g. **00:30 Asia/Kolkata** or whatever is currently configured on the service; do not change it in this doc)
- **Night runner also:** `POST /api/internal/cron/purge-attendance` (second step in `night` mode)
- **Behaviour (expiry endpoint):**
  1. Expire overdue subscriptions (inclusive end dates, Asia/Kolkata business date).
  2. Activate scheduled successors via existing lifecycle rules.
  3. Queue **Group 2** USERINFO for members **without** effective membership on that business date.
  4. **Never** queues Group 1.

## Job B — Morning: reactivation recovery

- **Path:** `POST /api/internal/cron/reactivate-device-access` (via `morning` mode only)
- **Schedule:** add a **second schedule** on the **same** Render Cron Job: **`30 1 * * *` UTC** = **07:00 Asia/Kolkata**
- **Command on that schedule:** `python scripts/run_expiry_sync.py morning`
- **Behaviour:**
  1. Select active members known deactivated on device who **do** have effective membership **today**.
  2. Queue **Group 1** only (per-device registration guards apply).
  3. Does not run expiry, attendance purge, or deactivate devices.

## Render configuration (not applied by this repo)

Single Cron Job service:

| Setting | Value |
|---------|--------|
| Env | `API_BASE_URL`, `CRON_SECRET` (and optional `CRON_REQUEST_TIMEOUT_SECONDS`) |
| Schedule 1 (existing) | Unchanged — command `python scripts/run_expiry_sync.py night` |
| Schedule 2 (add) | `30 1 * * *` UTC — command `python scripts/run_expiry_sync.py morning` |

Do **not** create a second Cron Job service.

## PUSH registration guards

Group-only USERINFO commands are queued **per active device serial** only when:

- A **completed** `DATA USER` command exists for that PIN on that serial, and
- No later **completed** `DELETE USERINFO` revoked it, and
- No **pending/executing** initial `DATA USER` blocks ordering, and
- No **pending/executing** USERINFO with the same Grp already exists.

See `core/push_device_registration.py`. Members registered only via bulk USERINFO (no `DATA USER` in history) are **not** eligible until a `DATA USER` succeeds on that serial.