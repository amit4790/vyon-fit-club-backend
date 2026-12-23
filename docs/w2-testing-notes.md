# W2 testing notes — invoice WhatsApp intent

## SQLite vs PostgreSQL (`id` column)

Production schema (GMS migration `r1s2t3u4v5w6`): `BIGINT` primary key with `IDENTITY`.

SQLite pytest fixtures use `BigIntIdentityPk` (`BigInteger` on PostgreSQL, `Integer` autoincrement on SQLite) so inserts do not require an explicit `id`. PostgreSQL DDL/runtime behaviour is unchanged.

Remaining differences:

| Area | SQLite tests | PostgreSQL production |
|------|----------------|------------------------|
| Primary key type | INTEGER AUTOINCREMENT | BIGINT IDENTITY |
| Partial unique indexes (subscriptions) | `sqlite_where` on model | `postgresql_where` |
| Concurrent duplicate staging | Serialized; proves unique + recovery | True cross-connection races need `TEST_DATABASE_URL` + table from `r1s2t3u4v5w6` |

## Concurrency claims

W2 unit/integration tests cover **sequential** idempotency and a **best-effort** two-session SQLite barrier test. They do **not** prove PostgreSQL behaviour under concurrent payment API requests. Add optional Postgres integration tests when `TEST_DATABASE_URL` is wired (same pattern as AsyncBiz GMS outbox tests).

## Phase test obligations (W2–W7)

| Phase | Required coverage |
|-------|-------------------|
| W2 | Payment capture, intent staging, classification, transaction atomicity, API compatibility |
| W3 | Outbox, events, worker claims, retry/failure |
| W4 | Contact, eligibility, entitlement, consent, templates |
| W5 | Checkbox/API contract, default false, entitlement UX |
| W6 | PDF media, secure access, send, ledger/wallet failures |
| W7 | E2E delivery, duplicates, retries, activation safeguards |

Tests must be **created** for each phase before that phase is considered complete (execution per CI/local policy).