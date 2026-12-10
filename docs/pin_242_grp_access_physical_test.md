# PIN 242 physical test log — Grp access (TBS2254700504)

On-site verification for **Karishma Sharma** (PIN **242**) on production device **`TBS2254700504`** before enabling nightly `sync-expired-memberships` cron.

**Do not enable cron** until every step below is **Pass** and post-test sign-off is complete.

---

## 1. Pre-flight terminal check

- [ ] **Time Period 2:** Sun–Sat = `00:00` – `00:00` (Main Menu → Access Control → Time Period → **2**).
- [ ] **Access Control Group 2:** Linked to Time Period 2 (Main Menu → Access Control → Access Control Group → **2**).
- [ ] **Group 1 & Time Period 1:** Unchanged from gym policy (active members).
- [ ] **Production DB:** `alembic upgrade head` applied (`members.device_access_grp` exists).

```bash
# From backend/ (uses DATABASE_URL or local .env)
alembic current
alembic upgrade head
```

```sql
-- Confirm column (Neon / prod)
SELECT column_name
FROM information_schema.columns
WHERE table_name = 'members' AND column_name = 'device_access_grp';
```

---

## 2. Step-by-step verification

| Step | Action | Expected backend / queue | Expected terminal & door | Pass / Fail & notes |
|------|--------|---------------------------|---------------------------|---------------------|
| **1. Baseline** | PIN 242 face scan **before** any command | Member 242 active membership; `device_access_enabled` true or null; `device_access_grp` null or `1` | Face match; door unlocks | |
| **2. Queue deactivate** | `python scripts/dry_run_grp_access_command.py --pin 242 --action deactivate --queue` | Row in `device_commands` with `\tGrp=2\t`, status → `completed`; `response` contains `Return=0`; member `device_access_enabled=false`, `device_access_grp=2` | User Mgt. → 242: Access Group **2**, Face **1**, Profile Photo **1**, Apply Group Time Period **Enabled** | |
| **3. Physical denial** | PIN 242 face scan at terminal | Punch may log; member stays `device_access_grp=2` | Face match UI; invalid time-period / access denied; **door locked** | |
| **4. Queue restore** | `python scripts/dry_run_grp_access_command.py --pin 242 --action restore --queue` | New command `\tGrp=1\t`, ACK `Return=0`; `device_access_enabled=true`, `device_access_grp=1` | User Mgt. → 242: Access Group **1**, Face **1**, Profile Photo **1** | |
| **5. Physical restore** | PIN 242 face scan again (no re-enrolment) | Active membership in DB | Face match; door unlocks without new BIOPHOTO | |

### Commands (run from `backend/`)

```bash
# Read-only snapshot (before/after each queue step)
python scripts/verify_member_device_access_state.py --pin 242

# Queue (pilot only: pin 242 + serial TBS2254700504)
python scripts/dry_run_grp_access_command.py --pin 242 --action deactivate --queue
python scripts/dry_run_grp_access_command.py --pin 242 --action restore --queue

# Dry-run wire string only (no DB write)
python scripts/dry_run_grp_access_command.py --pin 242 --action deactivate --dry-run
```

### SQL — member state

```sql
SELECT id, full_name,
       device_access_enabled, device_access_grp,
       device_sync_status, last_device_sync_at
FROM members
WHERE id = 242;
```

### SQL — latest USERINFO commands for PIN 242 on device

```sql
SELECT id, command_id, status, created_at, completed_at,
       LEFT(command, 200) AS command_preview,
       response, error_message
FROM device_commands
WHERE device_serial = 'TBS2254700504'
  AND command ILIKE '%PIN=242%'
  AND command ILIKE '%USERINFO%'
ORDER BY id DESC
LIMIT 10;
```

**ACK success:** `response` should include `Return=0` (see `routes/device.py`).  
**Wire content:** must include `Pri=0`, `Grp=2` (deactivate) or `Grp=1` (restore), `TZ=0000000100000000`, `Verify=-1`. Must **not** include `Pri=1` or `DELETE USERINFO`.

### Render logs (optional)

Search for `Queued member access` / `Grp=2` / `member_id": 242` around queue time; confirm `getrequest` delivered command and `devicecmd` ACK.

---

## 3. Post-test rollout sign-off

Only after steps 1–5 are **Pass**:

- [ ] **Drop old stash** (destructive DELETE USERINFO WIP — do **not** apply it):

  ```bash
  git stash list
  git stash drop stash@{0}   # only if message is device-expiry-wip
  ```

- [ ] **One-shot catch-up cron** (production API + `CRON_SECRET`):

  ```bash
  curl -sS -X POST "https://<your-api-host>/api/internal/cron/sync-expired-memberships" \
    -H "X-Cron-Secret: $CRON_SECRET"
  ```

- [ ] **Verify catch-up commands:** sample `device_commands` for recently expired members — `Grp=2`, `Pri=0`; **zero** `DELETE USERINFO` and **zero** `Pri=1` for membership expiry.

- [ ] **Enable Render cron** on `POST /api/internal/cron/sync-expired-memberships` (daily schedule already documented in `routes/internal.py`).

---

## Rollback note

If restore fails on device but DB shows `Grp=1`, queue restore again or use admin single-member device sync after fixing terminal Group 2 schedule. Do not use `DELETE USERINFO` or `Pri=1` for expiry.