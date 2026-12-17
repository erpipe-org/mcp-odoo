"""Live checks for creating one draft vendor bill through the approval flow."""

from typing import Any


_HEADER = {
    "move_type": ("selection", None),
    "journal_id": ("many2one", "account.journal"),
    "company_id": ("many2one", "res.company"),
    "partner_id": ("many2one", "res.partner"),
    "currency_id": ("many2one", "res.currency"),
    "fiscal_position_id": ("many2one", "account.fiscal.position"),
    "date": ("date", None),
    "invoice_date": ("date", None),
    "invoice_date_due": ("date", None),
    "ref": ("char", None),
    "invoice_line_ids": ("one2many", "account.move.line"),
}
_UI_READONLY = {"move_type", "partner_id", "invoice_date", "invoice_line_ids"}
_LINE = {
    "name": ("char", None),
    "account_id": ("many2one", "account.account"),
    "product_id": ("many2one", "product.product"),
    "product_uom_id": ("many2one", "uom.uom"),
    "quantity": ("float", None),
    "price_unit": ("float", None),
    "discount": ("float", None),
    "tax_ids": ("many2many", "account.tax"),
}


def needs_bill_exception(
    model: str, operation: str, values: dict, context: dict, metadata: dict
) -> bool:
    """Leave already-writable payloads on the normal validation path."""
    return (
        model == "account.move"
        and operation.strip().lower() == "create"
        and values.get("move_type", context.get("default_move_type")) == "in_invoice"
        and any(
            isinstance(metadata.get(key), dict) and metadata[key].get("readonly")
            for key in _UI_READONLY & values.keys()
        )
    )


def _positive_id(value: Any) -> bool:
    return type(value) is int and value > 0


def _command(value: Any, opcode: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 3
        and type(value[0]) is int
        and value[0] == opcode
        and type(value[1]) is int
        and value[1] == 0
    )


def _check_fields(values: dict, metadata: dict, *, line: bool = False) -> None:
    schema = _LINE if line else _HEADER
    for field, value in values.items():
        meta = metadata.get(field)
        if (
            field not in schema
            or not isinstance(meta, dict)
            or (meta.get("type"), meta.get("relation")) != schema[field]
            or type(meta.get("readonly")) is not bool
            or (meta["readonly"] and (line or field not in _UI_READONLY))
        ):
            raise ValueError(f"Unsupported or readonly vendor bill field: {field}")
        if meta["type"] == "many2one" and not _positive_id(value):
            if field != "fiscal_position_id" or value is not False:
                raise ValueError(f"{field} requires a positive record ID")
        if field == "tax_ids" and not (
            isinstance(value, list)
            and len(value) == 1
            and _command(value[0], 6)
            and isinstance(value[0][2], list)
            and all(_positive_id(i) for i in value[0][2])
        ):
            raise ValueError("tax_ids requires one [6, 0, [existing tax IDs]] command")


def check_bill_defaults(client: Any, values: dict, context: dict) -> None:
    """Recheck mutable prerequisites before execution using the approved context."""
    if context.keys() - {"allowed_company_ids", "default_move_type"} or (
        context.get("default_move_type", "in_invoice") != "in_invoice"
    ):
        raise ValueError("Unsupported vendor bill context")
    companies = context.get("allowed_company_ids", [])
    if "allowed_company_ids" in context and not (
        isinstance(companies, list)
        and len(companies) == 1
        and _positive_id(companies[0])
    ):
        raise ValueError("Expected one allowed company ID")
    defaults = client.execute_method(
        "account.move", "default_get", ["state", "move_type"], context=context
    )
    if defaults.get("state") != "draft" or (
        values.get("move_type", defaults.get("move_type")) != "in_invoice"
    ):
        raise ValueError("Odoo defaults do not resolve to a draft vendor bill")
    rows = client.execute_method(
        "account.journal",
        "read",
        [values["journal_id"]],
        fields=["active", "type", "company_id"],
        context=context,
    )
    if (
        len(rows) != 1
        or rows[0].get("id") != values["journal_id"]
        or rows[0].get("active") is not True
        or rows[0].get("type") != "purchase"
    ):
        raise ValueError("Vendor bills require an active purchase journal")
    company = rows[0].get("company_id")
    if (
        not isinstance(company, (list, tuple))
        or not company
        or not _positive_id(company[0])
        or values.get("company_id", company[0]) != company[0]
        or (companies and companies[0] != company[0])
    ):
        raise ValueError("Journal and bill company must match")


def bill_create_metadata(
    client: Any, values: dict, context: dict, metadata: dict
) -> dict:
    """Return a request-local metadata overlay; never rewrite approved values."""
    if not {"partner_id", "journal_id", "invoice_line_ids"} <= values.keys():
        raise ValueError(
            "Vendor bill creation requires partner, journal and invoice lines"
        )
    _check_fields(values, metadata)
    lines = values["invoice_line_ids"]
    if not isinstance(lines, list) or not lines:
        raise ValueError("Vendor bill creation requires new invoice lines")
    check_bill_defaults(client, values, context)
    line_meta = client.get_model_fields("account.move.line")
    if not line_meta or "error" in line_meta:
        raise ValueError("Missing live invoice line metadata")
    for command in lines:
        if (
            not _command(command, 0)
            or not isinstance(command[2], dict)
            or not command[2]
        ):
            raise ValueError("invoice_line_ids accepts only [0, 0, {...}] commands")
        _check_fields(command[2], line_meta, line=True)
    return {
        **metadata,
        **{
            key: dict(metadata[key], readonly=False)
            for key in _UI_READONLY & values.keys()
        },
    }
