# Device access cron jobs (membership ↔ ZKTeco Grp)

Two internal API endpoints with separate responsibilities. Both use `POST` with header `X-Cron-Secret: $CRON_SECRET`.

## Render deployment (one service)

| Setting | Value |
|---------|--------|
| Service | `vyon-sync-expired-memberships` (existing) |
| Command | `python scripts/run_expiry_sync.py scheduled` |
| Schedule | `30 1,16 * * *` UTC |
| Env | `API_BASE_URL`, `CRON_SECRET`, `CRON_REQUEST_TIMEOUT_SECONDS` |

Render Cron Job services support **one** cron expression and **one** command. The comma-separated hour list runs the **same** command at both times; the runner picks night vs morning from UTC clock inside a narrow window.

| UTC trigger | IST | Resolved mode | API behaviour |
|-------------|-----|---------------|---------------|
| **01:30** | 07:00 | `morning` | `POST /api/internal/cron/reactivate-device-access` only |
| **16:30** | 22:00 | `night` | `POST /api/internal/cron/sync-expired-memberships`, then `POST /api/internal/cron/purge-attendance` |

### Scheduled dispatch windows

`scheduled` mode does **not** infer mode from hour `1` or `16` alone. Each run must fall in a **15-minute** UTC window starting at the scheduled minute:

- **Morning:** `01:30`–`01:44` UTC inclusive (minute-of-day `90`–`104`)
- **Night:** `16:30`–`16:44` UTC inclusive (minute-of-day `990`–`1004`)

Runs outside both windows exit with code **1** and make **no** API calls (delayed or manual mis-invocation fails safe).

### Manual modes (not separate Render schedules)

For ops and tests:

```text
python scripts/run_expiry_sync.py night
python scripts/run_expiry_sync.py morning
```

## Night endpoint — expiry and Group 2 deactivation

`POST /api/internal/cron/sync-expired-memberships`

1. Expire overdue subscriptions (inclusive end dates, Asia/Kolkata business date).
2. Activate scheduled successors via existing lifecycle rules.
3. Queue **Group 2** for members **without** effective membership on that business date.
4. **Never** queues Group 1.

Night execution also runs attendance purge (`purge-attendance`).

## Morning endpoint — reactivation recovery

`POST /api/internal/cron/reactivate-device-access`

1. Known-deactivated members with effective membership today (see repository query).
2. Queue **Group 1** only (per-device registration guards apply).
3. Does not expire memberships or purge attendance.

## PUSH registration guards

See `core/push_device_registration.py` — `DATA USER` per serial, exact PIN tokens, dedup on in-flight USERINFO.