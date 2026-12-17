"""Approval flow for a single vendor bill with UI-readonly invoice fields."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from odoo_mcp import server


@pytest.fixture
def request_args():
    return {
        "model": "account.move",
        "operation": "create",
        "context": {"allowed_company_ids": [7]},
        "values": {
            "move_type": "in_invoice",
            "invoice_date": "2026-01-02",
            "journal_id": 5,
            "company_id": 7,
            "partner_id": 11,
            "fiscal_position_id": False,
            "invoice_line_ids": [
                [0, 0, {"account_id": 13, "price_unit": 125, "tax_ids": [[6, 0, [17]]]}]
            ],
        },
    }


@pytest.fixture
def app():
    fields = {
        "account.move": {
            "move_type": {"type": "selection", "readonly": True},
            "partner_id": {
                "type": "many2one",
                "relation": "res.partner",
                "readonly": True,
            },
            "date": {"type": "date", "readonly": False},
            "invoice_date": {"type": "date", "readonly": True},
            "journal_id": {
                "type": "many2one",
                "relation": "account.journal",
                "readonly": False,
            },
            "company_id": {
                "type": "many2one",
                "relation": "res.company",
                "readonly": False,
            },
            "fiscal_position_id": {
                "type": "many2one",
                "relation": "account.fiscal.position",
                "readonly": False,
            },
            "invoice_line_ids": {
                "type": "one2many",
                "relation": "account.move.line",
                "readonly": True,
            },
        },
        "account.move.line": {
            "account_id": {
                "type": "many2one",
                "relation": "account.account",
                "readonly": False,
            },
            "price_unit": {"type": "float", "readonly": False},
            "tax_ids": {
                "type": "many2many",
                "relation": "account.tax",
                "readonly": False,
            },
        },
    }
    journal = {
        "id": 5,
        "type": "purchase",
        "active": True,
        "company_id": [7, "Example"],
    }
    defaults = {"state": "draft", "move_type": "entry"}
    writes = []

    def execute(model, method, *args, **kwargs):
        if (model, method) == ("account.move", "default_get"):
            return dict(
                defaults,
                move_type=kwargs["context"].get(
                    "default_move_type", defaults["move_type"]
                ),
            )
        if (model, method) == ("account.journal", "read"):
            return [journal]
        writes.append((model, method, args, kwargs))
        return 21

    client = SimpleNamespace(
        get_model_fields=fields.__getitem__, execute_method=execute
    )
    state = SimpleNamespace(
        odoo=client, write_approvals={}, get_client=lambda name: (name, client)
    )
    return SimpleNamespace(
        ctx=SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state)),
        fields=fields,
        journal=journal,
        defaults=defaults,
        writes=writes,
        approvals=state.write_approvals,
    )


@pytest.mark.parametrize("use_default", [False, True])
@pytest.mark.parametrize("accounting_date", [None, "2026-02-01"])
def test_bill_approval_roundtrip(
    app, request_args, monkeypatch, use_default, accounting_date
):
    if accounting_date:
        request_args["values"]["date"] = accounting_date
    if use_default:
        request_args["context"]["default_move_type"] = request_args["values"].pop(
            "move_type"
        )
    original = deepcopy(request_args)
    fields = deepcopy(app.fields)
    preview = server.preview_write(**request_args)
    assert preview["success"]
    assert not server.execute_approved_write(
        app.ctx, preview["approval"], confirm=True
    )["success"]
    report = server.validate_write(app.ctx, **request_args)
    assert report["success"] and report["approval_status"]["stored"], report
    approval = report["approval"]
    assert approval["token"] == preview["approval"]["token"]
    assert app.fields == fields and request_args == original
    monkeypatch.delenv("ODOO_MCP_ENABLE_WRITES", raising=False)
    assert not server.execute_approved_write(app.ctx, approval, confirm=True)["success"]
    monkeypatch.setenv("ODOO_MCP_ENABLE_WRITES", "1")
    assert not server.execute_approved_write(app.ctx, approval, confirm=False)[
        "success"
    ]
    assert not app.writes
    assert server.execute_approved_write(app.ctx, approval, confirm=True)["success"]
    assert not server.execute_approved_write(app.ctx, approval, confirm=True)["success"]
    assert app.writes == [
        (
            "account.move",
            "create",
            (original["values"],),
            {"context": original["context"]},
        )
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"move_type": "entry"},
        {"move_type": "out_invoice"},
        {"move_type": "in_refund"},
        {"state": "posted"},
        {"line_ids": []},
        {"journal_id": True},
        {"partner_id": 0},
        {"company_id": 8},
        {"invoice_line_ids": []},
        {"auto_post": "at_date"},
    ],
)
def test_unsupported_header(app, request_args, change):
    request_args["values"].update(change)
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.approvals


@pytest.mark.parametrize(
    "context",
    [
        {"default_move_type": "out_invoice"},
        {"allowed_company_ids": [8]},
        {"allowed_company_ids": [7, 8]},
        {"default_state": "posted"},
        {"default_line_ids": []},
        {"check_move_validity": False},
    ],
)
def test_unsafe_context(app, request_args, context):
    request_args["context"] = context
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.approvals


@pytest.mark.parametrize(
    "command",
    [
        [1, 23, {"price_unit": 42}],
        [4, 23, 0],
        [False, 0, {"price_unit": 42}],
        [0, False, {"price_unit": 42}],
        [0, 0, {}],
        [0, 0, {"move_id": 5}],
        [0, 0, {"tax_base_amount": 125}],
        [0, 0, {"tax_repartition_line_id": 21}],
        [0, 0, {"tax_ids": [[0, 0, {"name": "new"}]]}],
        [0, 0, {"tax_ids": [[6, 0, [True]]]}],
        [0, 0, {"tax_ids": [[6, 0, [0]]]}],
        [0, 0, {"tax_ids": [[6, 0, [1]], [6, 0, [2]]]}],
    ],
)
def test_invalid_second_line(app, request_args, command):
    request_args["values"]["invoice_line_ids"].append(command)
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.approvals


@pytest.mark.parametrize("change", ["default", "journal", "company", "inactive"])
def test_live_preconditions_at_validation_and_execution(
    app, request_args, monkeypatch, change
):
    monkeypatch.setenv("ODOO_MCP_ENABLE_WRITES", "1")
    approval = server.validate_write(app.ctx, **request_args)["approval"]
    if change == "default":
        app.defaults["state"] = "posted"
    elif change == "company":
        app.journal["company_id"] = [8, "Other"]
    elif change == "inactive":
        app.journal["active"] = False
    else:
        app.journal["type"] = "sale"
    assert not server.execute_approved_write(app.ctx, approval, confirm=True)["success"]
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.writes


@pytest.mark.parametrize(
    "change", ["child", "relation", "readonly", "tax_relation", "batch", "write"]
)
def test_exception_scope(app, request_args, change):
    if change == "child":
        app.fields["account.move.line"] = {"error": "denied"}
    elif change == "relation":
        app.fields["account.move"]["invoice_line_ids"]["relation"] = "other"
    elif change == "readonly":
        app.fields["account.move.line"]["price_unit"]["readonly"] = True
    elif change == "tax_relation":
        app.fields["account.move.line"]["tax_ids"]["relation"] = "other"
    elif change == "batch":
        request_args["values_list"] = [request_args.pop("values")]
    else:
        request_args.update(operation="write", record_ids=[21])
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.approvals


@pytest.mark.parametrize("change", [{"readonly": True}, {"type": "datetime"}])
def test_accounting_date_requires_writable_date_metadata(app, request_args, change):
    request_args["values"]["date"] = "2026-02-01"
    app.fields["account.move"]["date"].update(change)
    assert not server.validate_write(app.ctx, **request_args)["success"]
    assert not app.approvals


def test_untrusted_metadata_cannot_store_approval(app, request_args):
    metadata = app.fields["account.move"]
    for field in metadata.values():
        field["readonly"] = False
    report = server.validate_write(app.ctx, fields_metadata=metadata, **request_args)
    assert not report["approval_status"]["stored"]
    assert not app.approvals


def test_native_writable_fields_keep_generic_validation(app, request_args, monkeypatch):
    app.fields["account.move"]["move_type"]["readonly"] = False
    request_args["values"] = {"move_type": "in_invoice"}
    report = server.validate_write(app.ctx, **request_args)
    assert report["approval_status"]["stored"]
    monkeypatch.setenv("ODOO_MCP_ENABLE_WRITES", "1")
    assert server.execute_approved_write(app.ctx, report["approval"], confirm=True)[
        "success"
    ]
