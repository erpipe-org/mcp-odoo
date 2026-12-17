#!/usr/bin/env python3
"""Create and read back a draft vendor bill in disposable Compose databases."""

import argparse
import asyncio
import socket
import sys
from datetime import date, timedelta
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from odoo_mcp.odoo_client import OdooClient
from odoo_compose_smoke import (
    ADMIN_LOGIN,
    ADMIN_PASSWORD,
    DB_PASSWORD,
    DB_USER,
    DEFAULT_VERSIONS,
    VersionTarget,
    compose_cmd,
    compose_env,
    decode_tool_json,
    generate_json2_api_key,
    mcp_env,
    run,
    wait_for_http,
    wait_for_xmlrpc,
)


async def check_bill(target, transport, api_key=None):
    client = OdooClient(
        f"http://127.0.0.1:{target.port}",
        target.database,
        ADMIN_LOGIN,
        ADMIN_PASSWORD,
        transport=transport,
        api_key=api_key,
    )
    rpc = client.execute_method

    def fixture(model, **values):
        result = rpc(model, "create", values)
        return result[0] if isinstance(result, list) else result

    company = rpc("res.company", "search", [], limit=1)[0]
    fiscal_country = rpc(
        "res.company", "read", [company], fields=["account_fiscal_country_id"]
    )[0]["account_fiscal_country_id"]
    if fiscal_country:
        country = fiscal_country[0]
    else:
        country = rpc("res.country", "search", [["code", "=", "BE"]], limit=1)[0]
        rpc("res.company", "write", [company], {"account_fiscal_country_id": country})
    account_company = (
        {"company_ids": [[6, 0, [company]]]}
        if "company_ids" in client.get_model_fields("account.account")
        else {"company_id": company}
    )
    suffix = "X" if transport == "xmlrpc" else "J"
    expense = fixture(
        "account.account",
        name="Expense",
        code=f"MCPE{suffix}",
        account_type="expense",
        **account_company,
    )
    payable = fixture(
        "account.account",
        name="Payable",
        code=f"MCPP{suffix}",
        account_type="liability_payable",
        reconcile=True,
        **account_company,
    )
    partner = fixture(
        "res.partner", name="Smoke vendor", property_account_payable_id=payable
    )
    journal = fixture(
        "account.journal",
        name="Smoke purchases",
        code=f"MB{suffix}",
        type="purchase",
        company_id=company,
    )
    tax = fixture(
        "account.tax",
        name=f"Smoke 20% {suffix}",
        country_id=country,
        tax_group_id=fixture(
            "account.tax.group", name=f"Smoke {suffix}", country_id=country
        ),
        type_tax_use="purchase",
        amount_type="percent",
        amount=20,
        company_id=company,
    )
    today = date.today()
    values = {
        "move_type": "in_invoice",
        "partner_id": partner,
        "journal_id": journal,
        "company_id": company,
        "date": (today - timedelta(days=1)).isoformat(),
        "invoice_date": (today - timedelta(days=2)).isoformat(),
        "fiscal_position_id": False,
        "invoice_line_ids": [
            [
                0,
                0,
                {
                    "name": "Smoke expense",
                    "quantity": 1,
                    "price_unit": 125,
                    "account_id": expense,
                    "tax_ids": [[6, 0, [tax]]],
                },
            ]
        ],
    }
    request = {
        "model": "account.move",
        "operation": "create",
        "values": values,
        "context": {"allowed_company_ids": [company]},
    }
    before = rpc("account.move", "search", [])
    env = mcp_env(target, transport=transport, api_key=api_key)
    env.update(ODOO_MCP_ENABLE_WRITES="1", ODOO_MCP_ELICIT_WRITES="0")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "odoo_mcp"], env=env
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(tool, arguments):
            return decode_tool_json(
                await session.call_tool(tool, arguments=arguments), tool
            )

        preview = await call("preview_write", request)
        assert preview["success"], preview
        validation = await call("validate_write", request)
        assert validation["success"] and validation["approval_status"]["stored"], (
            validation
        )
        assert preview["approval"]["token"] == validation["approval"]["token"]
        result = await call(
            "execute_approved_write",
            {
                "approval": validation["approval"],
                "confirm": True,
            },
        )
        assert result["success"], result

    ids = result["result"]
    ids = ids if isinstance(ids, list) else [ids]
    assert len(ids) == 1 and set(rpc("account.move", "search", [])) - set(
        before
    ) == set(ids)
    bill = rpc(
        "account.move",
        "read",
        ids,
        fields=[
            "move_type",
            "state",
            "date",
            "invoice_date",
            "partner_id",
            "journal_id",
            "invoice_line_ids",
            "amount_untaxed",
            "amount_tax",
            "amount_total",
            "fiscal_position_id",
        ],
    )[0]
    assert bill["state"] == "draft" and bill["move_type"] == "in_invoice", bill
    assert bill["date"] == values["date"], bill
    assert bill["invoice_date"] == values["invoice_date"], bill
    assert bill["partner_id"][0] == partner and bill["journal_id"][0] == journal
    assert not bill["fiscal_position_id"] and len(bill["invoice_line_ids"]) == 1
    assert (bill["amount_untaxed"], bill["amount_tax"], bill["amount_total"]) == (
        125,
        25,
        150,
    ), bill
    line = rpc(
        "account.move.line",
        "read",
        bill["invoice_line_ids"],
        fields=["account_id", "tax_ids", "reconciled"],
    )[0]
    assert (
        line["account_id"][0] == expense
        and line["tax_ids"] == [tax]
        and not line["reconciled"]
    )
    print(
        f"PASS {target.version} stdio/{transport}: draft, both dates, tax and total verified",
        flush=True,
    )


def smoke(version, timeout):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    target = VersionTarget(
        version, f"mcp-bill-{uuid4().hex[:10]}", port, 0, "mcp_bill_smoke"
    )
    env = compose_env(target)
    try:
        run(compose_cmd(target, "up", "-d", "db"), env=env)
        run(
            compose_cmd(
                target,
                "run",
                "--rm",
                "odoo",
                "--stop-after-init",
                "-d",
                target.database,
                "-i",
                "base,account",
                "--without-demo=all",
                "--db_host=db",
                "--db_port=5432",
                "--db_user",
                DB_USER,
                "--db_password",
                DB_PASSWORD,
            ),
            env=env,
            timeout=900,
        )
        key = generate_json2_api_key(target, env) if version.startswith("19.") else None
        run(compose_cmd(target, "up", "-d", "odoo"), env=env)
        wait_for_http(port, timeout)
        wait_for_xmlrpc(target, timeout)
        asyncio.run(check_bill(target, "xmlrpc"))
        if key:
            asyncio.run(check_bill(target, "json2", key))
    finally:
        run(compose_cmd(target, "down", "-v", "--remove-orphans"), env=env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--versions", nargs="+", default=DEFAULT_VERSIONS)
    parser.add_argument("--timeout", type=int, default=360)
    args = parser.parse_args()
    for version in args.versions:
        smoke(version, args.timeout)
