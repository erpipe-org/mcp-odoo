"""
MCP tools: write domain.

Includes: preview_write, validate_write, execute_approved_write,
chatter_post, execute_method + WriteConfirmation + elicitation logic.
"""

import base64
import hashlib
import json
import os
import stat
import xmlrpc.client
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional

from mcp.server.elicitation import ElicitationResult
from mcp.server.mcpserver import Context, Elicit, Resolve
from pydantic import Field

from .agent_tools import (
    build_approval_token,
    build_write_preview_report,
    validate_write_report,
    verify_write_approval,
)
from .audit import record_write_event
from .diagnostics import (
    DESTRUCTIVE_METHODS,
    JSON2_POSITIONAL_ARG_MAP,
    classify_method_safety,
)
from .tool_helpers import (
    looks_like_html,
    max_attachment_upload_bytes,
    normalize_domain_input,
    odoo_major_version,
    truthy_env,
    validate_method_name,
    validate_model_name,
)
from .write_policy import chatter_direct_enabled, side_effect_method_allowed, writes_enabled
from .rate_limit import check_rate
from .server_core import (
    DESTRUCTIVE_TOOL,
    PREVIEW_TOOL,
    READ_ONLY_TOOL,
    WRITE_APPROVAL_TTL_SECONDS,
    WriteConfirmation,
    ELICIT_WRITES_ENV,
    mcp,
    _app_context,
    _resolve_odoo,
    register_write_approval,
    require_validated_write_approval,
    restrict_attachment_upload_path,
    write_approval_payload,
)

_FROM_PATH_SUFFIX = "_from_path"

# Odoo serializes XML-RPC responses with allow_none=False, so a method that
# returns None executes (and commits) server-side, then faults with this text.
_NONE_MARSHAL_FAULT_MARKER = "cannot marshal None unless allow_none is enabled"


def _read_attachment_source_file(path: Path, cap: int) -> bytes:
    """Open, size-check, and read ``path`` through a single file descriptor.

    ``restrict_attachment_upload_path`` only proves the path was inside a
    trusted root *at resolve time*. A writable upload root still leaves a
    TOCTOU window between that check and the read: the entry on disk could
    be swapped for a symlink pointing outside the root before we get to it.
    Opening once with ``O_NOFOLLOW`` (refuses a symlink as the final path
    component) and deriving both the size cap and the hash from the bytes
    read through that same fd closes the gap — the size/hash checked are
    always the bytes actually returned, not a stale ``stat()`` from an
    earlier, possibly-swapped file.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ValueError(f"{path} does not exist or is not a regular file") from exc
    with os.fdopen(fd, "rb") as handle:
        file_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError(f"{path} does not exist or is not a regular file")
        if file_stat.st_size > cap:
            raise ValueError(
                f"{path} is {file_stat.st_size} bytes; cap is {cap} "
                "(raise ODOO_MCP_MAX_ATTACHMENT_UPLOAD_BYTES to allow it)"
            )
        return handle.read()


def _resolve_binary_from_path_fields(
    values: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, str]]:
    """Replace ``<field>_from_path`` entries with a content fingerprint.

    Lets a caller attach a local file (e.g. a resume) to an Odoo binary field
    without ever putting the base64 content in a tool call — the content
    would otherwise have to pass through the calling agent's context, which
    does not scale past a few hundred KB.

    Returns ``(values, real_base64_by_field)``. The returned ``values`` dict
    only ever holds a ``sha256:<hex>:<byte length>`` fingerprint for each
    resolved field — safe to hash into the approval token, store, and echo
    back to the caller. The real base64 is returned separately so it can be
    stored server-side only (see ``register_write_approval``) and substituted
    back in at execution time (see ``_execute_approved_write_gated``).
    """
    values = dict(values)
    resolved: Dict[str, str] = {}
    for key in [k for k in values if k.endswith(_FROM_PATH_SUFFIX)]:
        real_field = key[: -len(_FROM_PATH_SUFFIX)]
        if real_field in values:
            raise ValueError(f"pass either {real_field!r} or {key!r}, not both")
        raw_path = values.pop(key)
        path = restrict_attachment_upload_path(str(raw_path))
        data = _read_attachment_source_file(path, max_attachment_upload_bytes())
        digest = hashlib.sha256(data).hexdigest()
        values[real_field] = f"sha256:{digest}:{len(data)}"
        resolved[real_field] = base64.b64encode(data).decode("ascii")
    return values, resolved


def _srv() -> Any:
    """Late import of server module to resolve patchable symbols at call time."""
    from . import server
    return server


def _write_elicitation_message(approval: Dict[str, Any]) -> str:
    """Render a human-readable summary of the pending write."""
    operation = str(approval.get("operation") or "?")
    model = str(approval.get("model") or "?")
    record_ids = approval.get("record_ids") or []
    values = approval.get("values") or {}
    instance = str(approval.get("instance") or "default")
    lines = [f"Odoo write pending approval: {operation} on {model}"]
    if record_ids:
        lines.append(f"Records: {record_ids}")
    if values:
        changes = ", ".join(
            f"{key} -> {json.dumps(value, default=str)[:80]}"
            for key, value in sorted(values.items())
        )
        lines.append(f"Changes: {changes}")
    lines.append(f"Instance: {instance}")
    return "\n".join(lines)


def _resolve_write_confirmation(
    approval: Dict[str, Any], ctx: Context
) -> WriteConfirmation | Elicit[WriteConfirmation]:
    """Use MRTR on modern clients and preserve token fallback elsewhere."""
    if not truthy_env(ELICIT_WRITES_ENV):
        return WriteConfirmation(approve=True)
    capabilities = ctx.client_capabilities
    elicitation = getattr(capabilities, "elicitation", None)
    supports_form = elicitation is not None and (
        getattr(elicitation, "form", None) is not None
        or getattr(elicitation, "url", None) is None
    )
    if not supports_form:
        return WriteConfirmation(approve=True)
    return Elicit(_write_elicitation_message(approval), WriteConfirmation)


# Python 3.10 wraps Annotated defaults of None in Optional, hiding Resolve.
_DIRECT_CALL_REVIEW = object()


async def _elicit_write_confirmation(
    ctx: Context, approval: Dict[str, Any]
) -> tuple[str, Optional[str]]:
    """Ask the human via MCP elicitation when ODOO_MCP_ELICIT_WRITES=1.

    Returns (decision, detail): "skipped" (gate off), "approved",
    "declined", or "unsupported" (client cannot elicit — fall back to the
    token flow).
    """
    if not truthy_env(ELICIT_WRITES_ENV):
        return "skipped", None
    try:
        result = await ctx.elicit(
            message=_write_elicitation_message(approval),
            schema=WriteConfirmation,
        )
    except Exception as exc:
        return "unsupported", str(exc)
    data = getattr(result, "data", None)
    if (
        getattr(result, "action", None) == "accept"
        and data is not None
        and data.approve
    ):
        return "approved", None
    return "declined", str(getattr(result, "action", "declined"))


@mcp.tool(
    description="Preview create, write, or unlink without executing it",
    annotations=PREVIEW_TOOL,
    structured_output=True,
)
def preview_write(
    model: str,
    operation: str,
    values: Optional[Dict[str, Any]] = None,
    values_list: Optional[List[Dict[str, Any]]] = None,
    record_ids: Optional[List[int]] = None,
    context: Optional[Dict[str, Any]] = None,
    instance: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a canonical approval token for a later approved write.

    Batch create: pass ``values_list`` (one dict per record, max 100) —
    executes as a single atomic Odoo ``create(vals_list)`` call.
    """
    try:
        validate_model_name(model)
        report = build_write_preview_report(
            model=model,
            operation=operation,
            values=values,
            values_list=values_list,
            record_ids=record_ids,
            context=context,
            instance=_srv().resolve_instance_name(instance),
        )
        record_write_event(
            "preview",
            outcome="success" if report.get("success") else "rejected",
            model=model,
            operation=str(operation).strip().lower(),
            record_ids=[int(rid) for rid in record_ids or []],
            instance=_srv().resolve_instance_name(instance),
            token=str((report.get("approval") or {}).get("token") or "") or None,
        )
        return report
    except Exception as e:
        return {"success": False, "tool": "preview_write", "error": str(e)}


@mcp.tool(
    description="Validate a standard write payload against optional fields_get metadata",
    annotations=READ_ONLY_TOOL,
    structured_output=True,
)
def validate_write(
    ctx: Context,
    model: str,
    operation: str,
    values: Optional[Dict[str, Any]] = None,
    values_list: Optional[List[Dict[str, Any]]] = None,
    record_ids: Optional[List[int]] = None,
    context: Optional[Dict[str, Any]] = None,
    fields_metadata: Optional[Dict[str, Any]] = None,
    use_live_metadata: bool = True,
    instance: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate write shape and return an approval payload when safe."""
    try:
        validate_model_name(model)
        instance_name = _srv().resolve_instance_name(instance)

        resolved_binary_values: Dict[str, Any] = {}
        if values:
            values, resolved_binary_values = _resolve_binary_from_path_fields(values)
        if resolved_binary_values and (fields_metadata is not None or not use_live_metadata):
            return {
                "success": False,
                "tool": "validate_write",
                "error": (
                    "*_from_path uploads require validation against trusted live "
                    "Odoo metadata; call with use_live_metadata=True (the default) "
                    "and no explicit fields_metadata."
                ),
            }

        metadata_source = "input" if fields_metadata is not None else "none"
        if fields_metadata is None and use_live_metadata:
            metadata_source = "server"
            _, odoo = _resolve_odoo(ctx, instance)
            fields_metadata = odoo.get_model_fields(model)
            if "error" in fields_metadata:
                return {
                    "success": False,
                    "tool": "validate_write",
                    "error": fields_metadata["error"],
                    "metadata_used": {"fields_get": False, "source": metadata_source},
                }
            if not fields_metadata:
                return {
                    "success": False,
                    "tool": "validate_write",
                    "error": "live fields_get metadata was empty; refusing to approve writes",
                    "metadata_used": {"fields_get": False, "source": metadata_source},
                    "approval_status": {
                        "stored": False,
                        "source": metadata_source,
                        "reason": "trusted live metadata was empty",
                    },
                }
        report = validate_write_report(
            model=model,
            operation=operation,
            values=values,
            values_list=values_list,
            record_ids=record_ids,
            context=context,
            fields_metadata=fields_metadata,
            metadata_source=metadata_source,
            instance=instance_name,
        )
        trusted_live_metadata = (
            metadata_source == "server"
            and isinstance(fields_metadata, dict)
            and bool(fields_metadata)
        )
        if trusted_live_metadata:
            stored = register_write_approval(
                _app_context(ctx),
                report,
                resolved_binary_values=resolved_binary_values or None,
            )
            report["approval_status"] = {
                "stored": stored,
                "expires_in_seconds": WRITE_APPROVAL_TTL_SECONDS,
                "source": metadata_source,
            }
        else:
            report["approval_status"] = {
                "stored": False,
                "source": metadata_source,
                "reason": (
                    "execute_approved_write requires validation against trusted "
                    "live Odoo fields_get metadata"
                ),
            }
        record_write_event(
            "validate",
            outcome=(
                "approved" if report["approval_status"].get("stored") else "rejected"
            ),
            model=model,
            operation=str(operation).strip().lower(),
            record_ids=[int(rid) for rid in record_ids or []],
            instance=instance_name,
            token=str((report.get("approval") or {}).get("token") or "") or None,
            detail=None if report.get("success") else "validation issues present",
        )
        return report
    except Exception as e:
        return {"success": False, "tool": "validate_write", "error": str(e)}


@mcp.tool(
    name="execute_approved_write",
    description="Execute a previously previewed and confirmed standard write",
    annotations=DESTRUCTIVE_TOOL,
    structured_output=True,
)
async def execute_approved_write_tool(
    ctx: Context,
    approval: Dict[str, Any],
    confirm: bool = False,
    review: Annotated[
        ElicitationResult[WriteConfirmation], Resolve(_resolve_write_confirmation)
    ] = _DIRECT_CALL_REVIEW,  # type: ignore[assignment]
) -> Dict[str, Any]:
    """Tool entry point: era-portable human confirmation, then the sync gates."""
    if review is _DIRECT_CALL_REVIEW:
        # Direct Python callers bypass MCP dependency resolution.
        decision, detail = await _elicit_write_confirmation(ctx, approval)
    else:
        data = getattr(review, "data", None)
        approved = (
            getattr(review, "action", None) == "accept"
            and data is not None
            and data.approve
        )
        decision = "approved" if approved else "declined"
        detail = str(getattr(review, "action", "declined"))
    if decision == "declined":
        record_write_event(
            "elicit",
            outcome="declined",
            model=str(approval.get("model") or "") or None,
            operation=str(approval.get("operation") or "") or None,
            instance=str(approval.get("instance") or "") or None,
            token=str(approval.get("token") or "") or None,
            detail=detail,
        )
        return {
            "success": False,
            "tool": "execute_approved_write",
            "error": "write declined by the human reviewer via elicitation",
        }
    return execute_approved_write(ctx, approval, confirm)


def execute_approved_write(
    ctx: Context,
    approval: Dict[str, Any],
    confirm: bool = False,
) -> Dict[str, Any]:
    """Execute create/write/unlink only after token, confirm, and env gates pass."""
    report = _execute_approved_write_gated(ctx, approval, confirm)
    safe_record_ids = [
        int(rid)
        for rid in approval.get("record_ids") or []
        if isinstance(rid, (int, str)) and str(rid).isdigit()
    ]
    record_write_event(
        "execute",
        outcome="success" if report.get("success") else "denied",
        model=str(approval.get("model") or "") or None,
        operation=str(approval.get("operation") or "") or None,
        record_ids=safe_record_ids,
        instance=str(approval.get("instance") or "") or None,
        token=str(approval.get("token") or "") or None,
        detail=report.get("error"),
    )
    return report


def _execute_approved_write_gated(
    ctx: Context,
    approval: Dict[str, Any],
    confirm: bool,
) -> Dict[str, Any]:
    """Run every write gate and the final execution; audit-free inner body."""
    try:
        is_valid, _ = verify_write_approval(approval)
        if not is_valid:
            return {
                "success": False,
                "tool": "execute_approved_write",
                "error": (
                    "approval token does not match the canonical payload; "
                    "re-run preview_write and validate_write"
                ),
            }
        app_context = _app_context(ctx)
        validation_record = require_validated_write_approval(app_context, approval)
        if validation_record is None:
            return {
                "success": False,
                "tool": "execute_approved_write",
                "error": (
                    "approval token has not been validated in this server session "
                    "or has expired; call validate_write first"
                ),
            }
        if write_approval_payload(approval) != validation_record.get("payload"):
            return {
                "success": False,
                "tool": "execute_approved_write",
                "error": "approval payload does not match the stored validation record",
            }
        if not confirm:
            return {
                "success": False,
                "tool": "execute_approved_write",
                "error": "confirm=true is required for destructive execution",
            }
        if not writes_enabled():
            return {
                "success": False,
                "tool": "execute_approved_write",
                "error": "write execution disabled; set ODOO_MCP_ENABLE_WRITES=1 to enable",
            }

        model = str(approval.get("model", ""))
        operation = str(approval.get("operation", "")).strip().lower()
        validate_model_name(model)
        if operation not in {"create", "write", "unlink"}:
            raise ValueError("operation must be one of create, write, or unlink")

        values = dict(approval.get("values") or {})
        resolved_binary_values = validation_record.get("resolved_binary_values") or {}
        for field_name, real_base64 in resolved_binary_values.items():
            # The client only ever held a sha256 fingerprint for these fields
            # (see _resolve_binary_from_path_fields) — swap in the real base64
            # that the server read from disk at validate_write time.
            if field_name in values:
                values[field_name] = real_base64
        values_list = approval.get("values_list")
        record_ids = [int(record_id) for record_id in approval.get("record_ids") or []]
        context = dict(approval.get("context") or {})
        kwargs: Dict[str, Any] = {"context": context} if context else {}
        if operation == "create" and values_list is not None:
            args: List[Any] = [list(values_list)]
        elif operation == "create":
            args = [values]
        elif operation == "write":
            args = [record_ids, values]
        else:
            args = [record_ids]

        approval_instance = str(approval.get("instance") or "") or None
        if (
            approval_instance is None
            or approval_instance == _srv().resolve_default_instance_name()
        ):
            odoo = app_context.odoo
        else:
            _, odoo = app_context.get_client(approval_instance)

        result = odoo.execute_method(model, operation, *args, **kwargs)
        app_context.write_approvals.pop(str(approval.get("token", "")), None)
        return {
            "success": True,
            "tool": "execute_approved_write",
            "model": model,
            "operation": operation,
            "result": result,
            "instance": approval_instance or _srv().resolve_default_instance_name(),
        }
    except Exception as e:
        return {"success": False, "tool": "execute_approved_write", "error": str(e)}


# Odoo grew ``message_post(body_is_html=...)`` in 17.0 specifically for RPC
# callers: without it a ``str`` body is escaped (only a ``markupsafe.Markup``
# passes through, and RPC cannot carry one), so markup would reach the chatter
# as visible tags. Odoo 16 has no such parameter but also does not escape, so
# omitting it there is already correct.
_BODY_IS_HTML_MIN_MAJOR = 17


def _api_user_is_internal(odoo: Any) -> Optional[bool]:
    """Whether the API user is internal, or None when that cannot be read.

    ``message_post`` honours ``body_is_html`` only for ``base.group_user``
    members; ``res.users.share`` is the stored inverse of that membership.
    """
    try:
        uid = getattr(odoo, "uid", None)
        if uid is None:  # JSON-2 authenticates by key and never learns the uid
            uid = odoo.execute_method("res.users", "context_get")["uid"]
        rows = odoo.execute_method("res.users", "read", [uid], fields=["share"])
        return not rows[0]["share"]
    except Exception:
        return None


def _resolve_body_is_html(
    odoo: Any, *, body: str, body_is_html: bool
) -> tuple[bool, List[str]]:
    """Return whether to send ``body_is_html``, plus warnings for the caller.

    Best-effort, so a failed probe never blocks the post. An unknown version
    gets the flag: 17+ needs it, and 16 does not reject it either but passes
    it on to ``_notify_thread(**kwargs)``, where nothing reads it.
    """
    if not body_is_html and not looks_like_html(body):
        return False, []
    try:
        major = odoo_major_version(odoo)
    except Exception:
        major = None
    supported = major is None or major >= _BODY_IS_HTML_MIN_MAJOR

    if not body_is_html:
        if supported:
            return False, [
                "Body looks like HTML but body_is_html is not set. Odoo 17+ "
                "escapes it, so the tags show as text. Pass body_is_html=true "
                "to post it as markup."
            ]
        return False, [
            f"Body looks like HTML but body_is_html is not set. Odoo {major} does "
            "not escape message bodies, so it is rendered as markup anyway."
        ]

    if not supported:
        return False, [
            f"body_is_html is not applied: Odoo {major} has no such parameter. It "
            "does not escape message bodies, so the body is rendered as markup "
            "anyway."
        ]
    internal = _api_user_is_internal(odoo)
    if internal is None:
        return True, [
            "Odoo 17+ applies body_is_html only to internal users, and it could "
            "not be checked whether this API user is one. If not, the body is "
            "escaped and the tags show as text."
        ]
    if not internal:
        return True, [
            "body_is_html is not applied: Odoo 17+ honours it only for internal "
            "users and this API user is not one, so the body is escaped and the "
            "tags show as text."
        ]
    return True, []


def _build_chatter_payload(
    *,
    model: str,
    record_id: int,
    body: str,
    message_type: str,
    subtype_xmlid: Optional[str],
    partner_ids: Optional[List[int]],
    attachment_ids: Optional[List[int]],
    instance: str = "default",
    body_is_html: bool = False,
) -> Dict[str, Any]:
    """Build the canonical message_post call payload (deterministic ordering)."""
    kwargs: Dict[str, Any] = {"body": body, "message_type": message_type}
    if body_is_html:
        kwargs["body_is_html"] = True
    if subtype_xmlid:
        kwargs["subtype_xmlid"] = subtype_xmlid
    if partner_ids:
        kwargs["partner_ids"] = [int(pid) for pid in partner_ids]
    if attachment_ids:
        kwargs["attachment_ids"] = [int(aid) for aid in attachment_ids]
    return {
        "model": model,
        "method": "message_post",
        "record_ids": [int(record_id)],
        "kwargs": kwargs,
        "instance": instance or "default",
    }


@mcp.tool(
    description=(
        "Post a chatter message on a mail.thread record. Default mode requires "
        "an approval token returned from a preview call; set MCP_CHATTER_DIRECT=1 "
        "to bypass and post immediately."
    ),
    annotations=DESTRUCTIVE_TOOL,
    structured_output=True,
)
def chatter_post(
    ctx: Context,
    model: str,
    record_id: int,
    body: str,
    message_type: str = "comment",
    subtype_xmlid: Optional[str] = None,
    partner_ids: Optional[List[int]] = None,
    attachment_ids: Optional[List[int]] = None,
    approval: Optional[Dict[str, Any]] = None,
    confirm: bool = False,
    instance: Optional[str] = None,
    body_is_html: Annotated[
        bool,
        Field(
            description=(
                "Set true when body is HTML, so that Odoo renders it instead of "
                "showing the tags as text. The default posts body as plain text. "
                "Odoo 17+ honours it only for internal API users; Odoo 16 has no "
                "such option and always renders HTML."
            )
        ),
    ] = False,
) -> Dict[str, Any]:
    """Post a message on the chatter of a mail.thread-derived record.

    Modes:
    - Default (gated): first call returns ``mode=preview`` with an approval
      token. Re-call with the same arguments plus ``approval`` and
      ``confirm=true`` to send.
    - Direct (``MCP_CHATTER_DIRECT=1``): the message is posted on the first
      call without a token.

    Allowed ``message_type`` values: ``comment`` (default), ``notification``.

    ``body_is_html``: Odoo 17+ escapes a body sent over RPC unless this is
    set, so markup would otherwise arrive as visible tags. It is forwarded to
    ``message_post`` on 17+ (which added the parameter for exactly this case)
    and omitted on 16, which stores bodies verbatim anyway. Left off, the body
    is sent as plain text — unchanged behaviour. ``warnings`` says so when the
    body looks like markup without the flag, or when the flag is set but Odoo
    does not apply it. Deliberately not auto-detected: prose such as ``send to
    <a.schmidt@example.com>`` is indistinguishable from markup, and guessing
    wrong silently drops the text when Odoo renders the field.
    """
    try:
        instance_name, odoo = _resolve_odoo(ctx, instance)
        validate_model_name(model)
        if record_id < 1:
            raise ValueError("record_id must be greater than 0")
        body_text = (body or "").strip()
        if not body_text:
            raise ValueError("body must be a non-empty string")
        if message_type not in {"comment", "notification"}:
            raise ValueError("message_type must be 'comment' or 'notification'.")

        canonical = _build_chatter_payload(
            model=model,
            record_id=record_id,
            body=body_text,
            message_type=message_type,
            subtype_xmlid=subtype_xmlid,
            partner_ids=partner_ids,
            attachment_ids=attachment_ids,
            instance=instance_name,
            body_is_html=body_is_html,
        )
        token = build_approval_token(canonical)

        # The approval binds the flag as requested; only the call depends on the
        # detected version, so a flaky version probe cannot invalidate a token.
        send_html_flag, html_warnings = _resolve_body_is_html(
            odoo, body=body_text, body_is_html=body_is_html
        )
        call_kwargs = dict(canonical["kwargs"])
        if not send_html_flag:
            call_kwargs.pop("body_is_html", None)

        direct_mode = chatter_direct_enabled()
        if direct_mode:
            result = odoo.execute_method(
                model,
                "message_post",
                [record_id],
                **call_kwargs,
            )
            record_write_event(
                "chatter_post",
                outcome="success",
                model=model,
                operation="message_post",
                record_ids=[record_id],
                instance=instance_name,
                detail="direct mode",
            )
            direct: Dict[str, Any] = {
                "success": True,
                "mode": "direct",
                "model": model,
                "record_id": record_id,
                "approval_required": False,
                "result": result,
            }
            if html_warnings:
                direct["warnings"] = html_warnings
            return direct

        if approval is None:
            return {
                "success": True,
                "mode": "preview",
                "model": model,
                "record_id": record_id,
                "approval": {**canonical, "token": token},
                "warnings": [
                    "Preview only. Re-call chatter_post with the returned approval "
                    "and confirm=true to actually post."
                ]
                + html_warnings,
            }

        provided_token = str(approval.get("token", ""))
        if provided_token != token:
            raise ValueError(
                "Approval token does not match the chatter payload — re-run preview."
            )
        if not confirm:
            raise ValueError(
                "confirm=true is required to execute an approved chatter post."
            )

        result = odoo.execute_method(
            model,
            "message_post",
            [record_id],
            **call_kwargs,
        )
        record_write_event(
            "chatter_post",
            outcome="success",
            model=model,
            operation="message_post",
            record_ids=[record_id],
            instance=instance_name,
            token=provided_token,
        )
        executed: Dict[str, Any] = {
            "success": True,
            "mode": "execute",
            "model": model,
            "record_id": record_id,
            "approval_required": True,
            "result": result,
        }
        if html_warnings:
            executed["warnings"] = html_warnings
        return executed
    except Exception as e:
        return {"success": False, "error": str(e)}


def _normalize_execute_method_domain(
    method: str, args: List[Any], kwargs: Dict[str, Any]
) -> tuple[List[Any], Dict[str, Any]]:
    """Normalize known Odoo search-domain slots on execute_method before RPC."""
    names = JSON2_POSITIONAL_ARG_MAP.get(method, ())
    if "domain" not in names:
        return args, kwargs
    index = names.index("domain")
    if len(args) > index:
        args = list(args)
        args[index] = normalize_domain_input(args[index])
    keys = ("domain", "args") if method == "name_search" else ("domain",)
    for key in keys:
        if key in kwargs:
            kwargs = dict(kwargs)
            kwargs[key] = normalize_domain_input(kwargs[key])
    return args, kwargs


@mcp.tool(
    description="Execute a custom method on an Odoo model",
    annotations=DESTRUCTIVE_TOOL,
    structured_output=True,
)
def execute_method(
    ctx: Context,
    model: Annotated[
        str, Field(description="Technical Odoo model name, for example 'res.partner'.")
    ],
    method: Annotated[
        str,
        Field(
            description=(
                "Odoo model method to call; direct create, write, and unlink are blocked."
            )
        ),
    ],
    args: Annotated[
        Optional[List[Any]], Field(description="Optional positional method arguments.")
    ] = None,
    kwargs: Annotated[
        Optional[Dict[str, Any]], Field(description="Optional keyword method arguments.")
    ] = None,
    instance: Annotated[
        Optional[str],
        Field(description="Optional configured Odoo instance name; uses the default if omitted."),
    ] = None,
) -> Dict[str, Any]:
    """
    Execute a custom method on an Odoo model

    Parameters:
        model: The model name (e.g., 'res.partner')
        method: Method name to execute
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        Dictionary containing:
        - success: Boolean indicating success
        - result: Result of the method (if success)
        - error: Error message (if failure)
    """
    try:
        validate_model_name(model)
        validate_method_name(method)
        safety = classify_method_safety(method)
        if method in DESTRUCTIVE_METHODS:
            return {
                "success": False,
                "error": (
                    "Direct execute_method blocks create/write/unlink. Use "
                    "preview_write -> validate_write -> execute_approved_write."
                ),
            }
        review_required = safety["safety"] in {"side_effect", "unknown"}
        if (
            review_required
            and not side_effect_method_allowed(model, method)
            and not truthy_env("ODOO_MCP_ALLOW_UNKNOWN_METHODS")
        ):
            return {
                "success": False,
                "error": (
                    "Unreviewed side-effect methods are blocked by default. Review "
                    "custom source, then add the exact 'model.method' to the policy "
                    "file (ODOO_MCP_POLICY_FILE, default ./odoo_mcp_policy.json, "
                    "re-read on every request — see odoo_mcp_policy.json.example) "
                    "or to ODOO_MCP_ALLOWED_SIDE_EFFECT_METHODS=model.method, or "
                    "set ODOO_MCP_ALLOW_UNKNOWN_METHODS=1 only for trusted "
                    "deployments."
                ),
                "classification": safety,
            }
        args = args or []
        kwargs = kwargs or {}
        args, kwargs = _normalize_execute_method_domain(method, args, kwargs)

        instance_name, odoo = _resolve_odoo(ctx, instance)
        refusal = check_rate(instance_name, "execute_method")
        if refusal is not None:
            return refusal
        try:
            result = odoo.execute_method(model, method, *args, **kwargs)
        except xmlrpc.client.Fault as fault:
            if _NONE_MARSHAL_FAULT_MARKER not in str(fault.faultString or ""):
                raise
            # Odoo already executed and committed the call; only serializing
            # the None return value failed. Report success, not a phantom
            # failure that tempts a retry of a side-effect method.
            return {
                "success": True,
                "result": None,
                "warning": (
                    "Method executed and committed server-side; Odoo could not "
                    "marshal its None return value over XML-RPC, so no result "
                    "payload is available. Verify state with a read if needed."
                ),
            }
        return {"success": True, "result": result}
    except Exception as e:
        return {"success": False, "error": str(e)}
