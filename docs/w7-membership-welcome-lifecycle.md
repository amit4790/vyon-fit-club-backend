# W7 — Membership welcome event lifecycle (Vyon)

## Rule

`membership.welcome.requested` is **not** queued at member creation or subscription assignment. It is staged only after:

1. Payment capture persists the invoice snapshot.
2. `InvoicePdfService.render_invoice_pdf()` writes the PDF to disk.
3. `invoice.invoice_pdf_path` is set and the file exists.
4. Membership classification is **first-ever welcome** (not renewal).
5. The welcome outbox row is written in the **same database transaction** as payment capture (with invoice WhatsApp intent staging).

GMS consumes the event for **member projection / audit only** (Phase 2). Outbound invoice WhatsApp uses the **W2** intent (`vyon:invoice:{invoice_id}`) and GMS invoice dispatcher.

## Flow

```
Member → Assign subscription (pending invoice, no W7)
      → Capture payment → PDF on disk → W7 outbox (if welcome) + optional W2 intent (checkbox opt-in) → commit
      → GMS: W7 → projection refresh (skip send) ; W2/W6 → one Broadcast message per opted-in intent
```

## Idempotency

- Deterministic outbox `event_id` from `vyon:membership-welcome:{subscription_id}`.
- `BusinessOutboxWriter` returns existing row on duplicate stage.
- Re-running payment capture does not create a second welcome event.
- `_regenerate_invoice_pdf()` does **not** stage welcome (repair path only).

## PDF / transaction note

PDF files are written to local storage **before** `commit()`. If the DB transaction rolls back, an orphan PDF file may remain on disk without a visible outbox event — acceptable; the next successful capture retries staging.

## Retries

- PDF render failure: transaction rolls back; **no** W7 event.
- Welcome staging failure: rolls back invoice capture (including payment snapshot).

## Tests (operator)

```powershell
pytest tests/test_w7_invoice_triggered_welcome.py -q
pytest tests/test_w7_assign_subscription_welcome_integration.py -q
pytest tests/test_w7_membership_welcome_staging.py -q
pytest tests/test_w2_invoice_whatsapp_intent.py -q
```