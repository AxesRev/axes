"""Typed Salesforce tool: the LLM picks an operation, an object and fields; we build the SOQL and URL.

Objects are an enum (``common.salesforce_schema.GRANT_SOBJECTS`` plus the org's Share objects), and
fields are checked against the org's own ``describe()`` field lists before anything is sent. Ingestion
writes those lists to Redis; when the key is missing (Redis keeps nothing across restarts) the first
run rebuilds and writes them back. A wrong field comes back with close matches and the object's
fields instead of reaching Salesforce as an HTTP 400.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import time
from collections import OrderedDict
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from langgraph.config import get_config
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, create_model
from redis.asyncio import Redis
from simple_salesforce import Salesforce
from simple_salesforce.exceptions import SalesforceError
from sqlalchemy import select

from aegra_api.core.orm import get_metadata_session_maker
from aegra_api.settings import settings
from common.models import AppIntegration
from common.salesforce_schema import (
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

_ID_PATTERN = r"^[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?$"
_UNQUOTED_DATE_RE = re.compile(r"^(?:[0-9T:.\-+Z]+|[A-Z_]+(?::\d+)?)$")
_DATE_TYPES = frozenset({"date", "datetime", "time"})
_PERMISSION_FLAG_PREFIX = "Permissions"
_MAX_LISTED_FIELDS = 60

ReadOperation = Literal["query", "get_record"]
WriteOperation = Literal["query", "get_record", "create", "update", "delete"]
ConditionOperator = Literal["=", "!=", "<", "<=", ">", ">=", "LIKE", "IN", "NOT IN"]


class Condition(BaseModel):
    """One WHERE condition; conditions are joined with AND."""

    field: str = Field(description="Field on the object, or Relationship.Field (for example PermissionSet.Name).")
    op: ConditionOperator = "="
    value: str | bool | int | float | list[str] | None = Field(
        description="Value to compare with. A list for IN / NOT IN. null for IS NULL checks with = or !=."
    )


# --- field lists ---------------------------------------------------------------------------------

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
    """The org's field lists: process memory, then Redis, then ``describe()`` (written back to Redis)."""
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


# --- validation ----------------------------------------------------------------------------------


class _ToolInputError(ValueError):
    """Bad input the model can fix; its message goes back as the tool result."""


def _fields_of(schema: dict[str, Any], sobject: str) -> dict[str, dict[str, Any]]:
    return schema["objects"].get(sobject, {}).get("fields", {})


def _field_hint(fields: dict[str, dict[str, Any]], wrong: str) -> str:
    names = sorted(fields)
    close = difflib.get_close_matches(wrong, names, n=5, cutoff=0.6)
    plain = [n for n in names if not n.startswith(_PERMISSION_FLAG_PREFIX)]
    flags = len(names) - len(plain)
    listed = ", ".join(plain[:_MAX_LISTED_FIELDS]) + (" ..." if len(plain) > _MAX_LISTED_FIELDS else "")
    hint = f"Close matches: {', '.join(close)}. " if close else ""
    if flags:
        hint += (
            f"It also has {flags} system permission flags named Permissions<Name> (for example PermissionsApiEnabled). "
        )
    return hint + f"Fields: {listed}"


def _resolve_field(schema: dict[str, Any], sobject: str, name: str) -> dict[str, Any]:
    """Return the field's description, for ``Field`` or ``Relationship.Field``."""
    fields = _fields_of(schema, sobject)
    if "." not in name:
        if name not in fields:
            raise _ToolInputError(f"{sobject} has no field {name!r}. {_field_hint(fields, name)}")
        return fields[name]
    relationship, _, target_field = name.partition(".")
    reference = next((f for f in fields.values() if f.get("rel") == relationship), None)
    if reference is None:
        relationships = sorted(f["rel"] for f in fields.values() if f.get("rel"))
        raise _ToolInputError(
            f"{sobject} has no relationship {relationship!r}. Relationships: {', '.join(relationships)}"
        )
    known_targets = [t for t in reference.get("ref", []) if t in schema["objects"]]
    if not known_targets or "." in target_field:
        return {}
    for target in known_targets:
        if target_field in _fields_of(schema, target):
            return _fields_of(schema, target)[target_field]
    target_fields = _fields_of(schema, known_targets[0])
    raise _ToolInputError(
        f"{known_targets[0]} (via {relationship}) has no field {target_field!r}. {_field_hint(target_fields, target_field)}"
    )


def _soql_literal(value: Any, field_type: str | None) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if field_type in _DATE_TYPES and _UNQUOTED_DATE_RE.fullmatch(text):
        return text
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _where_clause(schema: dict[str, Any], sobject: str, conditions: list[Condition]) -> str:
    parts: list[str] = []
    for condition in conditions:
        field = _resolve_field(schema, sobject, condition.field)
        if field and not field.get("filter"):
            raise _ToolInputError(f"{sobject}.{condition.field} cannot be used in a filter.")
        field_type = field.get("type")
        if condition.op in ("IN", "NOT IN"):
            values = condition.value if isinstance(condition.value, list) else [condition.value]
            if not values:
                raise _ToolInputError(f"{condition.op} on {condition.field} needs at least one value.")
            literal = "(" + ", ".join(_soql_literal(v, field_type) for v in values) + ")"
        else:
            if isinstance(condition.value, list):
                raise _ToolInputError(f"Use IN or NOT IN to compare {condition.field} with a list.")
            literal = _soql_literal(condition.value, field_type)
        parts.append(f"{condition.field} {condition.op} {literal}")
    return " AND ".join(parts)


def _check_writable(schema: dict[str, Any], sobject: str, values: dict[str, Any], flag: str) -> None:
    if not values:
        raise _ToolInputError(f"{'create' if flag == 'create' else 'update'} needs values.")
    fields = _fields_of(schema, sobject)
    for name in values:
        if name not in fields:
            raise _ToolInputError(f"{sobject} has no field {name!r}. {_field_hint(fields, name)}")
        if not fields[name].get(flag):
            verb = "set when creating" if flag == "create" else "updated"
            raise _ToolInputError(f"{sobject}.{name} cannot be {verb}.")


# --- execution -----------------------------------------------------------------------------------


def _strip_attributes(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {k: _strip_attributes(v) for k, v in payload.items() if k != "attributes"}
    if isinstance(payload, list):
        return [_strip_attributes(v) for v in payload]
    return payload


def _format_output(status_code: int, body: str, soql: str | None = None) -> str:
    header = f"HTTP {status_code}" + (f"\nSOQL: {soql}" if soql else "")
    return truncate_tool_text(f"{header}\n\n{body.strip() or '(empty body)'}")


def _rest(
    sf: Salesforce,
    path: str,
    *,
    method: str = "GET",
    params: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    soql: str | None = None,
) -> str:
    try:
        result = sf.restful(path, method=method, params=params, json=body)
    except SalesforceError as err:
        try:
            status_code = int(getattr(err, "status", 400))
        except TypeError, ValueError:
            status_code = 400
        content = getattr(err, "content", str(err))
        text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
        return _format_output(status_code, text, soql)
    if result is None:
        return _format_output(204, "", soql)
    payload = _strip_attributes(result)
    text = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if isinstance(payload, (dict, list))
        else str(payload)
    )
    return _format_output(200, text, soql)


def _run_call(sf: Salesforce, schema: dict[str, Any], call: BaseModel) -> str:
    operation: str = call.operation  # type: ignore[attr-defined]
    sobject: str = call.sobject  # type: ignore[attr-defined]
    fields: list[str] = list(getattr(call, "fields", None) or ["Id"])
    record_id: str | None = getattr(call, "record_id", None)
    values: dict[str, Any] = dict(getattr(call, "values", None) or {})
    try:
        if operation in ("get_record", "update", "delete") and not record_id:
            raise _ToolInputError(f"{operation} needs record_id.")
        if operation == "query":
            for name in fields:
                _resolve_field(schema, sobject, name)
            soql = f"SELECT {', '.join(dict.fromkeys(fields))} FROM {sobject}"
            where = getattr(call, "where", None) or []
            if where:
                soql += f" WHERE {_where_clause(schema, sobject, where)}"
            soql += f" LIMIT {call.limit}"  # type: ignore[attr-defined]
            return _rest(sf, "query", params={"q": soql}, soql=soql)
        if operation == "get_record":
            for name in fields:
                _resolve_field(schema, sobject, name)
            return _rest(sf, f"sobjects/{sobject}/{record_id}", params={"fields": ",".join(fields)})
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


def _call_model(objects: list[str], *, allow_write: bool) -> type[BaseModel]:
    sobject_enum = Literal[tuple(objects)]  # type: ignore[valid-type]
    operations = WriteOperation if allow_write else ReadOperation
    model_fields: dict[str, Any] = {
        "operation": (
            operations,
            Field(
                description="query: SOQL built from fields/where/limit. get_record: one record by id."
                + (" create / update / delete: change one record." if allow_write else "")
            ),
        ),
        "sobject": (sobject_enum, Field(description="Salesforce object.")),
        "fields": (
            list[str] | None,
            Field(
                default=None,
                description="Fields to return (query, get_record). Field or Relationship.Field. Default Id.",
            ),
        ),
        "where": (list[Condition] | None, Field(default=None, description="query only: conditions, joined with AND.")),
        "limit": (int, Field(default=50, ge=1, le=200, description="query only: maximum rows.")),
        "record_id": (
            str | None,
            Field(default=None, pattern=_ID_PATTERN, description="Record id for get_record, update, delete."),
        ),
    }
    if allow_write:
        model_fields["values"] = (
            dict[str, Any] | None,
            Field(
                default=None,
                description='create / update: field values, for example {"AssigneeId": ..., "PermissionSetId": ...}.',
            ),
        )
    return create_model("SalesforceCall" if allow_write else "SalesforceReadCall", **model_fields)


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
) -> list[StructuredTool]:
    """Build the typed Salesforce tool for the connected org."""
    if not include_read and not include_write:
        return []

    sf = await _salesforce_client(runtime)
    schema = await _org_schema(runtime.context.tenant_id, sf)
    if not schema["objects"]:
        msg = "Salesforce describe returned no objects for this org"
        raise ValueError(msg)  # load_app_api_tools logs it and skips Salesforce tools
    call_model = _call_model(sorted(schema["objects"]), allow_write=include_write)

    def salesforce_api(**kwargs: Any) -> str:
        return _run_call(sf, schema, call_model.model_validate(kwargs))

    description = (
        "Read or change Salesforce records. Pick an operation and an object; fields and filters are checked "
        "against this org's fields before anything is sent. Use Relationship.Field to read a related record "
        "in the same call (for example PermissionSet.Name on PermissionSetAssignment)."
    )
    if not include_write:
        description = "Read Salesforce records. " + description.split(". ", 1)[1]

    logger.info(
        "salesforce_rest_tools: tenant_id=%s include_write=%s objects=%s",
        runtime.context.tenant_id.strip(),
        include_write,
        len(schema["objects"]),
    )
    return [
        StructuredTool.from_function(
            func=salesforce_api,
            name="salesforce_api",
            description=description,
            args_schema=call_model,
        )
    ]
