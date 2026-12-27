# W2 testing notes — invoice WhatsApp intent

## Database URLs (Vyon `.env`)

Three separate Postgres DSNs — **never interchangeable**:

| Env var | Purpose | Used by API / Alembic runtime? |
|---------|---------|--------------------------------|
| `DATABASE_URL` | Application + local dev API | **Yes** — sole runtime DSN (`database.session`) |
| `TEST_DATABASE_URL` | Main pytest / integration Postgres | **No** — loaded as `Settings.test_database_url` only so `.env` validates; optional tests call `require_integration_postgres_url()` |
| `MIGRATION_TEST_DATABASE_URL` | Disposable DB for Alembic migration roundtrip tests | **No** — `Settings.migration_test_database_url` for migration test modules only |

`TEST_DATABASE_URL` is **not** a throwaway variable from a one-off exercise; it is the standard integration database for this repo. `MIGRATION_TEST_DATABASE_URL` is the dedicated scratch DB for destructive migration tests.

Guards in `tests/pytest_postgres_url.py`:

- Skip optional Postgres tests when `TEST_DATABASE_URL` is unset (SQLite unit tests remain default).
- Fail if `TEST_DATABASE_URL` equals `DATABASE_URL` or `DATABASE_URL_PROD`.
- Fail if the database name does not contain `test` (dedicated integration DB).

## SQLite vs PostgreSQL (`id` column)

Production schema (GMS migration `r1s2t3u4v5w6`): `BIGINT` primary key with `IDENTITY`.

SQLite pytest fixtures use `BigIntIdentityPk` (`BigInteger` on PostgreSQL, `Integer` autoincrement on SQLite) so inserts do not require an explicit `id`. PostgreSQL DDL/runtime behaviour is unchanged.

Remaining differences:

| Area | SQLite tests | PostgreSQL production |
|------|----------------|------------------------|
| Primary key type | INTEGER AUTOINCREMENT | BIGINT IDENTITY |
| Partial unique indexes (subscriptions) | `sqlite_where` on model | `postgresql_where` |
| Duplicate intent recovery | Unit tests mock `IntegrityError` for both unique constraints | Same code path; optional `test_w2_invoice_whatsapp_postgres_concurrency.py` when `TEST_DATABASE_URL` is set |

## Concurrency claims

- **Proven in SQLite unit tests:** sequential idempotency; duplicate recovery for `uq_invoice_whatsapp_intents_invoice` and `uq_invoice_whatsapp_intents_idempotency` with association checks; unrelated unique/FK errors fail staging.
- **Not proven by SQLite:** cross-connection concurrent payment API requests.
- **Optional:** `tests/test_w2_invoice_whatsapp_postgres_concurrency.py` exercises two Postgres sessions when `TEST_DATABASE_URL` is configured and `invoice_whatsapp_delivery_intents` exists. Not executed in agent workflows unless explicitly run locally/CI.

## Welcome vs renewal classification

`classify_membership_message_class` treats a subscription as **renewal** only when the member has genuinely **preceding** subscription history:

1. **Queue ancestors** — walk `resume_after_subscription_id` backwards from the current row (lifecycle stack).
2. **Other rows** — count only if they are not **queued successors** of the current row (transitive `resume_after` reaches current) and not **orphan future scheduled** renewals (`status=scheduled`, no `resume_after`, `start_date >= current.start_date`).

`start_date` alone does not define order; stacked scheduled renewals linked to the anchor are successors, not priors.

Tests: `tests/test_membership_message_classification.py`.

## Phase test obligations (W2–W7)

| Phase | Required coverage |
|-------|-------------------|
| W2 | Payment capture, intent staging (`send_invoice_on_whatsapp` for welcome and renewal), classification, transaction atomicity, API compatibility |
| W3 | Outbox, events, worker claims, retry/failure |
| W4 | Contact, eligibility, entitlement, consent, templates |
| W5 | Checkbox/API contract, default false, entitlement UX |
| W6 | PDF media, secure access, send, ledger/wallet failures |
| W7 | E2E delivery, duplicates, retries, activation safeguards |

Tests must be **created** for each phase before that phase is considered complete (execution per CI/local policy).