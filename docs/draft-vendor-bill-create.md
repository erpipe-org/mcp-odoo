# Creating a draft vendor bill

Use the same arguments for `preview_write` and `validate_write` with live
metadata. Replace the example IDs with records from the selected instance.

```json
{
  "model": "account.move",
  "operation": "create",
  "context": {"allowed_company_ids": [1]},
  "values": {
    "move_type": "in_invoice",
    "company_id": 1,
    "journal_id": 5,
    "partner_id": 11,
    "invoice_date": "2026-01-02",
    "date": "2026-02-01",
    "invoice_line_ids": [
      [0, 0, {
        "name": "Service",
        "account_id": 13,
        "quantity": 1,
        "price_unit": 125,
        "tax_ids": [[6, 0, [17]]]
      }]
    ]
  }
}
```

`date` is the accounting date, independent of the document date (`invoice_date`)
and due date (`invoice_date_due`). Supply it as `YYYY-MM-DD` when writable, or
omit it to let Odoo determine the accounting date.

Review the validation result, then pass its unchanged `approval` to
`execute_approved_write` with `confirm=true` and server-side writes enabled.
Read back the resulting draft to verify the vendor, lines, taxes and totals.
Odoo computes tax lines; do not supply journal items or tax calculation fields.

## Scope of the readonly exception

Odoo 16 reports some draft inputs as readonly in `fields_get`. Only `move_type`,
`partner_id`, `invoice_date` and `invoice_line_ids` can receive this exception,
only for a single create using `values`. Already-writable inputs follow normal
validation when no exception is needed.

- Specify `in_invoice` in `move_type` or `context.default_move_type`. Omit
  `state`. The only other supported context key is `allowed_company_ids`
  with one company. Provide a vendor, an active purchase journal, and new lines.
  The journal must match any supplied company. Optional header inputs are
  `company_id`, `currency_id`, `date`, `invoice_date`, `invoice_date_due`, `ref` and
  `fiscal_position_id` (an ID or `false`).
- Only `[0, 0, values]` creates are allowed. Line fields are limited to writable
  `name`, `account_id`, `product_id`, `product_uom_id`, `quantity`, `price_unit`,
  `discount` and `tax_ids`. Assign taxes with one `[6, 0, ids]` command, using
  positive integer IDs or an empty list. No nested tax writes are allowed.
- Validation uses live metadata for both models. It checks `default_get` for
  draft state and any context-provided move type, and reads the journal. Both
  checks run again before execution. These are separate RPC calls, not a lock.
  Odoo enforces record access, related IDs, company rules and accounting
  constraints during `create`.

Run `uv run --python 3.12 --with-editable . scripts/odoo_vendor_bill_smoke.py`
to check the approval flow and read-back on disposable Compose databases.
