"""Salesforce field lists for the agent's typed Salesforce tool.

Ingestion builds them from ``describe()`` while it has the org open and writes them to Redis;
the agent reads them back, and rebuilds them itself when the key is missing (Redis keeps no data
across restarts). Both sides call ``build_salesforce_schema`` so they store the same shape.

Shape: ``{"objects": {"PermissionSetAssignment": {"fields": {"AssigneeId": {...}, ...},
"related_lists": ["PermissionSet.Assignments", "User.PermissionSetAssignments"]}, ...}}``
with each field trimmed to what the tool validates against (see ``trim_field``). ``related_lists`` are the
parent relationships that list an object's records (``GET sobjects/User/<id>/PermissionSetAssignments``),
taken from the parents' ``childRelationships``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from common.graph_tenancy import tenant_database

logger = logging.getLogger(__name__)

# Objects access grants read or write. Ingestion reads the same objects to build the graph.
GRANT_SOBJECTS: tuple[str, ...] = (
    "User",
    "Profile",
    "PermissionSet",
    "PermissionSetAssignment",
    "PermissionSetGroup",
    "PermissionSetGroupComponent",
    "Group",
    "GroupMember",
    "UserRole",
    "ObjectPermissions",
    "FieldPermissions",
    "UserRecordAccess",
)

SCHEMA_TTL_SECONDS = 7 * 24 * 3600
_SHARE_OBJECT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(__Share|Share)$")
_DESCRIBE_WORKERS = 8


def schema_key(tenant_id: str) -> str:
    """Redis key holding one tenant's Salesforce field lists."""
    return f"salesforce_schema:v2:{tenant_database(tenant_id)}"


def trim_field(field: dict[str, Any]) -> dict[str, Any]:
    """Keep only what the tool needs from one ``describe()`` field."""
    trimmed: dict[str, Any] = {"type": field.get("type")}
    if field.get("referenceTo"):
        trimmed["ref"] = list(field["referenceTo"])
    if field.get("relationshipName"):
        trimmed["rel"] = field["relationshipName"]
    for flag, key in (("filterable", "filter"), ("createable", "create"), ("updateable", "update")):
        if field.get(flag):
            trimmed[key] = True
    values = [p["value"] for p in field.get("picklistValues") or [] if p.get("active") and p.get("value")]
    if values:
        trimmed["values"] = values
    return trimmed


def trim_describe(describe: dict[str, Any]) -> dict[str, Any]:
    return {"fields": {f["name"]: trim_field(f) for f in describe.get("fields") or [] if f.get("name")}}


def share_object_names(global_describe: dict[str, Any]) -> list[str]:
    """Queryable ``*Share`` / ``*__Share`` objects from ``sf.describe()``."""
    return sorted(
        s["name"]
        for s in global_describe.get("sobjects") or []
        if s.get("queryable") and _SHARE_OBJECT_RE.fullmatch(str(s.get("name") or ""))
    )


def _describe(sf: Any, name: str) -> tuple[str, dict[str, Any] | None]:
    try:
        return name, getattr(sf, name).describe()
    except Exception as exc:  # noqa: BLE001 - an object missing in this org is skipped
        logger.info("salesforce_schema_describe_skipped name=%s error=%s", name, exc)
        return name, None


def _describe_all(sf: Any, names: Iterable[str]) -> dict[str, dict[str, Any]]:
    with ThreadPoolExecutor(max_workers=_DESCRIBE_WORKERS) as pool:
        described = dict(pool.map(lambda n: _describe(sf, n), list(names)))
    return {name: d for name, d in described.items() if d is not None}


def build_salesforce_schema(sf: Any, share_objects: Iterable[str] = ()) -> dict[str, Any]:
    """Describe ``GRANT_SOBJECTS`` plus ``share_objects`` with a simple_salesforce client (blocking).

    The objects' parents (the targets of their reference fields, such as Account for AccountShare) are
    described too, only to read which of their related lists hold the objects' records.
    """
    names = list(dict.fromkeys([*GRANT_SOBJECTS, *share_objects]))
    described = _describe_all(sf, names)
    objects = {name: trim_describe(d) for name, d in described.items()}
    parents = {t for o in objects.values() for f in o["fields"].values() for t in f.get("ref", [])} - set(described)
    for parent, describe in [*described.items(), *_describe_all(sf, sorted(parents)).items()]:
        for relationship in describe.get("childRelationships") or []:
            child, name = relationship.get("childSObject"), relationship.get("relationshipName")
            if child in objects and name:
                objects[child].setdefault("related_lists", []).append(f"{parent}.{name}")
    for described_object in objects.values():
        described_object["related_lists"] = sorted(set(described_object.get("related_lists", [])))
    return {"objects": objects}


def dumps_schema(schema: dict[str, Any]) -> str:
    return json.dumps(schema, separators=(",", ":"))


def loads_schema(raw: str | bytes | None) -> dict[str, Any] | None:
    if not raw:
        return None
    schema = json.loads(raw)
    return schema if isinstance(schema, dict) and schema.get("objects") else None
