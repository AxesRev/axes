"""Typed Salesforce tools: one tool per Salesforce object, built from the org's own describe() data.

No SOQL on purpose. SOQL is the only way to search or filter Salesforce records, but a typed query tool
has to carry each object's readable and filterable field names as enums in its schema: for the 12 grant
objects alone that came to ~17k tokens per model call (User has 192 fields), and the alternative, free-text
SOQL, is where the agent used to guess field names into HTTP 400s. Searching is the access graph's job
anyway: it already holds permission sets, groups, assignments and record shares with their Salesforce Ids,
and detection hands those Ids to the grant step. So these tools only read records whose Id the agent
already has (one record, or a parent's related list such as ``User.PermissionSetAssignments`` to see the
current state the graph may be behind on) and write.

The objects grants work with (``common.salesforce_schema.GRANT_SOBJECTS``) always have a tool. The org's
other objects (record share tables such as AccountShare or Project__Share) and the system permission
columns (``Permissions<Name>`` on PermissionSet and Profile) are left out until the model loads them with
``load_salesforce_objects``. What it loaded is read back from that tool's earlier results in the
transcript, and tools are rebuilt from it before every step, so a loaded tool is there from the next step.

Writable fields, their types and short picklists are typed properties in each tool's schema, related lists
are an enum, and unknown arguments are rejected, so most mistakes fail validation before anything is sent.
Ingestion writes the describe() data to Redis; when the key is missing (Redis keeps nothing across
restarts) the first run rebuilds and writes it back.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.messages import AnyMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.config import get_config
from langgraph.runtime import Runtime
from pydantic import BaseModel, ConfigDict, Field, create_model
from redis.asyncio import Redis
from simple_salesforce import Salesforce
from simple_salesforce.exceptions import SalesforceError
from sqlalchemy import select

from aegra_api.core.orm import get_metadata_session_maker
from aegra_api.settings import settings
from common.models import AppIntegration
from common.salesforce_schema import (
    GRANT_SOBJECTS,
    SCHEMA_TTL_SECONDS,
    build_salesforce_schema,
    dumps_schema,
    loads_schema,
    schema_key,
    share_object_names,
)
from examples.react_agent.context import Context
from examples.react_agent.nodes.tools import truncate_tool_text
from examples.react_agent.salesforce_client import make_salesforce_client

logger = logging.getLogger(__name__)

LOADER_TOOL_NAME = "load_salesforce_objects"
_TOOL_PREFIX = "salesforce_"
_ID_PATTERN = r"^[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?$"
_NUMBER_TYPES = frozenset({"double", "currency", "percent"})
_PERMISSION_FLAG_PREFIX = "Permissions"
_MAX_ENUM_PICKLIST = 25
"""Picklists with more values (time zones, every object name in ObjectPermissions.SobjectType) stay strings
in the schema: as enums they would cost thousands of tokens. Values written to them are checked at call time."""
_FORBID_EXTRA = ConfigDict(extra="forbid")

ReadOperation = Literal["get_record", "related_list"]
WriteOperation = Literal["get_record", "related_list", "create", "update", "delete"]


# --- describe() data -----------------------------------------------------------------------------

_redis: Redis | None = None
_schemas: dict[str, tuple[float, dict[str, Any]]] = {}
_SCHEMA_MEMORY_SECONDS = 600


def _redis_client() -> Redis | None:
    global _redis
    url = (settings.redis.REDIS_URL or "").strip()
    if not url:
        return None
    if _redis is None:
        _redis = Redis.from_url(url, decode_responses=True)
    return _redis


def _build_schema_blocking(sf: Salesforce) -> dict[str, Any]:
    return build_salesforce_schema(sf, share_object_names(sf.describe()))


async def _org_schema(tenant_id: str, sf: Salesforce) -> dict[str, Any]:
    """The org's describe() data: process memory, then Redis, then ``describe()`` (written back to Redis)."""
    key = schema_key(tenant_id)
    cached = _schemas.get(key)
    if cached is not None and time.monotonic() - cached[0] < _SCHEMA_MEMORY_SECONDS:
        return cached[1]
    client = _redis_client()
    schema: dict[str, Any] | None = None
    if client is not None:
        try:
            schema = loads_schema(await client.get(key))
        except Exception as exc:  # noqa: BLE001 - Redis down means describe instead
            logger.warning("salesforce_schema_redis_read_failed key=%s error=%s", key, exc)
    if schema is None:
        started = time.monotonic()
        schema = await asyncio.to_thread(_build_schema_blocking, sf)
        logger.info(
            "salesforce_schema_built key=%s objects=%s seconds=%.1f",
            key,
            len(schema["objects"]),
            time.monotonic() - started,
        )
        if not schema["objects"]:
            return schema
        if client is not None:
            try:
                await client.set(key, dumps_schema(schema), ex=SCHEMA_TTL_SECONDS)
            except Exception as exc:  # noqa: BLE001 - next run describes again
                logger.warning("salesforce_schema_redis_write_failed key=%s error=%s", key, exc)
    _schemas[key] = (time.monotonic(), schema)
    return schema


def _fields_of(schema: dict[str, Any], sobject: str) -> dict[str, dict[str, Any]]:
    return schema["objects"].get(sobject, {}).get("fields", {})


def _is_flag(name: str) -> bool:
    return name.startswith(_PERMISSION_FLAG_PREFIX)


# --- execution -----------------------------------------------------------------------------------


class _ToolInputError(ValueError):
    """Bad input the model can fix; its message goes back as the tool result."""


def _compact(payload: Any) -> Any:
    """Drop Salesforce's ``attributes`` blocks and empty (null / false) fields: a PermissionSet record has
    ~680 permission flags, nearly all false."""
    if isinstance(payload, dict):
        return {k: _compact(v) for k, v in payload.items() if k != "attributes" and v is not None and v is not False}
    if isinstance(payload, list):
        return [_compact(v) for v in payload]
    return payload


def _format_output(status_code: int, body: str) -> str:
    return truncate_tool_text(f"HTTP {status_code}\n\n{body.strip() or '(empty body)'}")


def _rest(sf: Salesforce, path: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> str:
    try:
        result = sf.restful(path, method=method, json=body)
    except SalesforceError as err:
        try:
            status_code = int(getattr(err, "status", 400))
        except TypeError, ValueError:
            status_code = 400
        content = getattr(err, "content", str(err))
        text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
        return _format_output(status_code, text)
    if result is None:
        return _format_output(204, "")
    payload = _compact(result)
    text = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if isinstance(payload, (dict, list))
        else str(payload)
    )
    if method == "GET":
        text = "(null and false fields are left out)\n" + text
    return _format_output(200, text)


def _check_writable(schema: dict[str, Any], sobject: str, values: dict[str, Any], flag: str) -> None:
    """What the schema cannot say: create-only vs update-only fields and long picklists."""
    if not values:
        raise _ToolInputError(f"{flag} needs values.")
    fields = _fields_of(schema, sobject)
    for name, value in values.items():
        field = fields[name]
        if not field.get(flag):
            verb = "set when creating" if flag == "create" else "updated"
            raise _ToolInputError(f"{sobject}.{name} cannot be {verb}.")
        allowed = field.get("values") or []
        if field.get("type") == "picklist" and allowed and value is not None and value not in allowed:
            close = difflib.get_close_matches(str(value), allowed, n=5, cutoff=0.6)
            hint = f" Close matches: {', '.join(close)}." if close else ""
            raise _ToolInputError(f"{value!r} is not a value of {sobject}.{name}.{hint}")


def _run_call(sf: Salesforce, schema: dict[str, Any], sobject: str, call: BaseModel) -> str:
    operation: str = call.operation  # type: ignore[attr-defined]
    record_id: str | None = call.record_id  # type: ignore[attr-defined]
    related_list: str | None = getattr(call, "related_list", None)
    values_model: BaseModel | None = getattr(call, "values", None)
    values = values_model.model_dump(exclude_unset=True) if values_model is not None else {}
    try:
        if operation != "create" and not record_id:
            what = "the parent record's id" if operation == "related_list" else "record_id"
            raise _ToolInputError(f"{operation} needs {what}.")
        if operation == "get_record":
            return _rest(sf, f"sobjects/{sobject}/{record_id}")
        if operation == "related_list":
            if not related_list:
                raise _ToolInputError(f"related_list needs related_list (which parent list of {sobject} records).")
            parent, _, relationship = related_list.partition(".")
            return _rest(sf, f"sobjects/{parent}/{record_id}/{relationship}")
        if operation == "create":
            _check_writable(schema, sobject, values, "create")
            return _rest(sf, f"sobjects/{sobject}", method="POST", body=values)
        if operation == "update":
            _check_writable(schema, sobject, values, "update")
            return _rest(sf, f"sobjects/{sobject}/{record_id}", method="PATCH", body=values)
        if operation == "delete":
            return _rest(sf, f"sobjects/{sobject}/{record_id}", method="DELETE")
        raise _ToolInputError(f"Unknown operation {operation!r}.")
    except _ToolInputError as exc:
        return f"Not sent: {exc}"


# --- tool schemas --------------------------------------------------------------------------------


def _enum(names: Sequence[str]) -> Any:
    return Literal[tuple(names)]  # type: ignore[valid-type]


def _value_type(field: dict[str, Any]) -> Any:
    kind = field.get("type")
    if kind == "boolean":
        return bool
    if kind == "int":
        return int
    if kind in _NUMBER_TYPES:
        return float
    values = field.get("values") or []
    if kind == "picklist" and 0 < len(values) <= _MAX_ENUM_PICKLIST:
        return _enum(values)
    return str


def _slim_values_schema(schema: dict[str, Any]) -> None:
    """Keep each value property to its type: no null alternative, no default, no title.

    Leaving a field out already means "do not set it", so the nullable wrapper Pydantic adds to optional
    fields only costs tokens (about 40 per field; User has 161 writable fields).
    """
    schema.pop("title", None)
    for name, prop in schema.get("properties", {}).items():
        options = [option for option in prop.get("anyOf", []) if option.get("type") != "null"]
        schema["properties"][name] = (
            options[0] if len(options) == 1 else {k: v for k, v in prop.items() if k == "anyOf"}
        )


_VALUES_CONFIG = ConfigDict(extra="forbid", json_schema_extra=_slim_values_schema)


def _object_model(
    sobject: str,
    described: dict[str, Any],
    *,
    allow_write: bool,
    loaded_flags: set[str],
) -> type[BaseModel]:
    fields: dict[str, dict[str, Any]] = described.get("fields", {})
    related_lists: list[str] = described.get("related_lists", [])
    model_fields: dict[str, Any] = {
        "operation": (
            WriteOperation if allow_write else ReadOperation,
            Field(
                description="get_record: one record, all its fields. related_list: the records a parent lists "
                "(for example a user's permission set assignments)."
                + (" create / update / delete: change one record." if allow_write else "")
            ),
        ),
        "record_id": (
            str | None,
            Field(
                default=None,
                pattern=_ID_PATTERN,
                description="The record's id; for related_list, the parent record's id.",
            ),
        ),
    }
    if related_lists:
        model_fields["related_list"] = (
            _enum(related_lists) | None,
            Field(default=None, description="related_list only: Parent.Relationship to list."),
        )
    writable = sorted(
        name
        for name, field in fields.items()
        if (field.get("create") or field.get("update")) and (not _is_flag(name) or name in loaded_flags)
    )
    if allow_write and writable:
        values = create_model(
            f"{sobject}Values",
            __config__=_VALUES_CONFIG,
            **{name: (_value_type(fields[name]) | None, None) for name in writable},
        )
        model_fields["values"] = (
            values | None,
            Field(default=None, description="create / update: field values to set."),
        )
    return create_model(f"{sobject}Call", __config__=_FORBID_EXTRA, **model_fields)


def _object_tool(
    sf: Salesforce,
    schema: dict[str, Any],
    sobject: str,
    *,
    allow_write: bool,
    loaded_flags: set[str],
) -> StructuredTool:
    call_model = _object_model(sobject, schema["objects"][sobject], allow_write=allow_write, loaded_flags=loaded_flags)

    def run(**kwargs: Any) -> str:
        return _run_call(sf, schema, sobject, call_model.model_validate(kwargs))

    verb = "Read or change" if allow_write else "Read"
    return StructuredTool.from_function(
        func=run,
        name=f"{_TOOL_PREFIX}{sobject}",
        description=f"{verb} Salesforce {sobject} records by id.",
        args_schema=call_model,
    )


# --- loading more objects ------------------------------------------------------------------------


def loaded_from_messages(messages: Sequence[AnyMessage]) -> tuple[list[str], set[str]]:
    """Objects (in load order) and permission flags earlier load_salesforce_objects calls loaded."""
    objects: list[str] = []
    flags: set[str] = set()
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name != LOADER_TOOL_NAME:
            continue
        artifact = message.artifact if isinstance(message.artifact, dict) else {}
        objects.extend(name for name in artifact.get("objects") or [] if name not in objects)
        flags.update(artifact.get("permission_flags") or [])
    return objects, flags


def _loader_tool(schema: dict[str, Any], loaded_objects: list[str]) -> StructuredTool:
    loadable = sorted(name for name in schema["objects"] if name not in GRANT_SOBJECTS and name not in loaded_objects)
    flag_owners: dict[str, list[str]] = {}
    for sobject in GRANT_SOBJECTS:
        for name, field in _fields_of(schema, sobject).items():
            if _is_flag(name) and (field.get("create") or field.get("update")):
                flag_owners.setdefault(name, []).append(sobject)
    all_flags = sorted(flag_owners)

    model_fields: dict[str, Any] = {}
    if loadable:
        model_fields["objects"] = (
            list[_enum(loadable)] | None,
            Field(default=None, description="Objects to get a tool for."),
        )
    model_fields["permission_flags"] = (
        list[str] | None,
        Field(
            default=None,
            description="System permission columns to make settable, as Permissions<Name> "
            "(for example PermissionsApiEnabled).",
        ),
    )
    args_model = create_model("LoadSalesforceObjects", __config__=_FORBID_EXTRA, **model_fields)

    def load(objects: list[str] | None = None, permission_flags: list[str] | None = None) -> tuple[str, dict[str, Any]]:
        new_objects = [name for name in dict.fromkeys(objects or []) if name not in loaded_objects]
        good_flags = [name for name in dict.fromkeys(permission_flags or []) if name in flag_owners]
        lines: list[str] = []
        if new_objects:
            lines.append("Loaded tools: " + ", ".join(f"{_TOOL_PREFIX}{name}" for name in new_objects) + ".")
        for name in good_flags:
            owners = ", ".join(f"{_TOOL_PREFIX}{owner}" for owner in flag_owners[name])
            lines.append(f"{name} can now be set with {owners}.")
        for name in dict.fromkeys(permission_flags or []):
            if name not in flag_owners:
                close = difflib.get_close_matches(name, all_flags, n=5, cutoff=0.6)
                hint = f" Close matches: {', '.join(close)}." if close else ""
                lines.append(f"No system permission column {name!r}.{hint}")
        if new_objects or good_flags:
            lines.append("They are available from your next step.")
        if not lines:
            lines.append("Nothing new to load.")
        return "\n".join(lines), {"objects": new_objects, "permission_flags": good_flags}

    return StructuredTool.from_function(
        func=load,
        name=LOADER_TOOL_NAME,
        description=(
            "Get typed tools for more Salesforce objects. At first only these objects have tools: "
            + ", ".join(GRANT_SOBJECTS)
            + ". Load a record share table (AccountShare, Project__Share, ...: who can see one record) to "
            "read or add record shares, and load system permission columns (Permissions<Name>) to set them "
            "on PermissionSet or Profile. Reading a record already returns its permission columns."
        ),
        args_schema=args_model,
        response_format="content_and_artifact",
    )


# --- client --------------------------------------------------------------------------------------


async def resolve_salesforce_integration_username(*, tenant_id: str) -> str:
    """Load the tenant's Salesforce integration username from Postgres."""
    normalized_tenant_id = tenant_id.strip()
    if not normalized_tenant_id:
        msg = "tenant_id is required for Salesforce grant tools"
        raise ValueError(msg)

    async with get_metadata_session_maker()() as session:
        result = await session.execute(
            select(AppIntegration).where(
                AppIntegration.tenant_id == normalized_tenant_id,
                AppIntegration.app_name == "salesforce",
            )
        )
        integration = result.scalar_one_or_none()

    if integration is None:
        msg = f"No Salesforce integration configured for tenant {normalized_tenant_id}"
        raise ValueError(msg)

    raw_username = integration.config.get("integration_username")
    if not isinstance(raw_username, str) or not raw_username.strip():
        msg = f"Salesforce integration_username missing for tenant {normalized_tenant_id}"
        raise ValueError(msg)

    return raw_username.strip()


_MAX_CACHED_RUNS = 16

_run_clients: OrderedDict[tuple[str, str], Salesforce] = OrderedDict()
"""(run_id, integration username) -> logged-in client. Tools are rebuilt before every agent step and a JWT
login costs ~1s, so one agent run logs in once and reuses the client; the next run logs in again."""


def _current_run_id() -> str:
    try:
        return str(get_config().get("configurable", {}).get("run_id") or "")
    except RuntimeError:  # called outside a graph run
        return ""


async def _salesforce_client(runtime: Runtime[Context]) -> Salesforce:
    integration_username = await resolve_salesforce_integration_username(tenant_id=runtime.context.tenant_id)
    run_id = _current_run_id()
    key = (run_id, integration_username)
    if run_id and key in _run_clients:
        return _run_clients[key]
    # The login is blocking HTTP: keep it off the event loop.
    sf = await asyncio.to_thread(make_salesforce_client, username=integration_username)
    if run_id:
        _run_clients[key] = sf
        while len(_run_clients) > _MAX_CACHED_RUNS:
            _run_clients.popitem(last=False)
    logger.info("salesforce_client_login run_id=%s", run_id or "(none)")
    return sf


async def build_salesforce_rest_tools(
    runtime: Runtime[Context],
    *,
    include_read: bool = True,
    include_write: bool = True,
    messages: Sequence[AnyMessage] = (),
) -> list[StructuredTool]:
    """One typed tool per grant object and per loaded object, plus the loader, for the connected org.

    ``messages`` is the transcript so far: objects and permission flags loaded in it get their tools.
    """
    if not include_read and not include_write:
        return []

    sf = await _salesforce_client(runtime)
    schema = await _org_schema(runtime.context.tenant_id, sf)
    if not schema["objects"]:
        msg = "Salesforce describe returned no objects for this org"
        raise ValueError(msg)  # load_app_api_tools logs it and skips Salesforce tools

    loaded_objects, loaded_flags = loaded_from_messages(messages)
    loaded_objects = [name for name in loaded_objects if name in schema["objects"]]
    core = [name for name in GRANT_SOBJECTS if name in schema["objects"]]

    def tool_for(sobject: str) -> StructuredTool:
        return _object_tool(sf, schema, sobject, allow_write=include_write, loaded_flags=loaded_flags)

    # Loaded tools go last so the tools before them, the start of the prompt, stay the same.
    tools = [
        *(tool_for(name) for name in core),
        _loader_tool(schema, loaded_objects),
        *(tool_for(name) for name in loaded_objects),
    ]
    logger.info(
        "salesforce_rest_tools: tenant_id=%s include_write=%s core=%s loaded=%s flags=%s",
        runtime.context.tenant_id.strip(),
        include_write,
        len(core),
        loaded_objects,
        sorted(loaded_flags),
    )
    return tools
