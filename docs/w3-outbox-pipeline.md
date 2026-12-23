# W3 — transactional outbox (Vyon app repo)

## Databases

| Table | Physical DB | Owner |
|-------|-------------|--------|
| `invoice_whatsapp_delivery_intents` | Vyon Postgres (`DATABASE_URL`) | W2 intent staging |
| `business_outbox_events` | **Same** Vyon Postgres | W3 source outbox |

GMS platform tables (`vyon_inbound_business_events`) live on **GMS Neon** — written by the GMS worker in `asyncbiz/gms-backend`.

## Transaction boundary

Payment capture → PDF → `stage_invoice_whatsapp_delivery_intent()` → `stage_invoice_whatsapp_intent_outbox_event()` → `commit()`.

Rollback on any failure removes both intent and outbox rows.

## Event contract

- **Type:** `invoice.whatsapp_intent.staged` (`business_outbox/event_types.py`)
- **Envelope:** `schema_version=1`, `business_system=vyon`, aggregate `invoice_whatsapp_delivery_intent/{id}`
- **Event ID:** deterministic UUID5 from intent `idempotency_key`
- **Payload:** `intent_id`, `invoice_id`, `subscription_id`, `idempotency_key`, optional `membership_message_class` (no PII)

## Worker

Vyon app does **not** run the outbox processor. The GMS repo worker (`scripts/run_vyon_business_outbox_worker.py`) claims rows on the Vyon DSN via `VYON_BUSINESS_DATABASE_URL`, accepts on GMS, then marks Vyon outbox `processed`.

## Local testing

Uses existing `TEST_DATABASE_URL` / SQLite unit tests. Optional Postgres concurrency tests require `business_outbox_events` on the test DB (`vyon_alembic` `r1s2t3u4v5w6`).

## Migrations

No new Vyon **app** Alembic revision in W3; DDL remains `vyon_alembic` `r1s2t3u4v5w6` on Vyon Neon. GMS adds inbound migrations on **platform** Neon (`p0b59`, `p0b60` org FK).

## Hardening

- `send_invoice_on_whatsapp` defaults **false**; omitted JSON field keeps legacy payment behaviour.
- Intent reuse validates invoice/member/subscription against persisted rows; subscription in outbox payload comes from invoice authority.
- Duplicate outbox `event_id` with different payload raises `BusinessOutboxConflictError` (not silent success).
- PDF generation may leave a file on disk if capture rolls back after render (pre-existing); DB intent/outbox still roll back with payment.