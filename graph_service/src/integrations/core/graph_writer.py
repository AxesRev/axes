"""App-agnostic graph writer: node and edge rows every integration emits, and the MERGE queries that write them.

An integration never writes Cypher. It builds these rows and calls the ``merge_*`` functions. Edge rows name their
ends by kind (``identity``, ``group``, ``profile``, ``connection``, ``scope``, ``resource``) plus app and external
id, so one writer handles every subject and target pair.
"""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from typing import Literal, TypedDict

from integrations.graph_db import graph_query

logger = logging.getLogger(__name__)

BATCH_SIZE = 500

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SubjectKind = Literal["identity", "group", "profile", "connection"]
"""Who can hold a permission. ``connection`` is everyone in the app (an org-wide grant)."""
TargetKind = Literal["scope", "resource"]
MemberKind = Literal["identity", "group", "profile"]
ContainerKind = Literal["group", "profile"]
"""A group holds identities and groups; a profile (bundle) holds profiles (a permission set group, say)."""

# Label and match keys per kind. Groups, scopes and resources have globally unique external ids.
_LABEL_BY_KIND: dict[str, str] = {
    "identity": "AppIdentity",
    "group": "Group",
    "profile": "Profile",
    "connection": "AppConnection",
    "scope": "Scope",
    "resource": "Resource",
}
_KINDS_MATCHED_BY_APP = frozenset({"identity", "profile", "connection"})


class ConnectionRef(TypedDict):
    app: str
    external_id: str


class TenantRow(TypedDict):
    external_id: str
    name: str


class AppConnectionRow(TypedDict):
    app: str
    external_id: str
    name: str
    extra: dict[str, object]


class ConnectionTenantRow(TypedDict):
    app: str
    connection_external_id: str
    tenant_external_id: str


class ScopeRow(TypedDict):
    external_id: str
    name: str
    kind: str
    connection_app: str
    connection_external_id: str


class ResourceRow(TypedDict):
    external_id: str
    name: str
    uri: str
    kind: str
    scope_external_id: str
    connection_app: str
    connection_external_id: str


class AppIdentityRow(TypedDict):
    app: str
    external_id: str
    name: str
    external: bool
    """An outside user (guest, portal user, outside collaborator): org-wide grants on the AppConnection skip them."""
    email: str | None
    """The person's email when the app gives a trustworthy one: it links the account to their Identity."""
    extra: dict[str, object]
    connection_app: str
    connection_external_id: str


class GroupRow(TypedDict):
    external_id: str
    name: str
    description: str
    attach_label: str
    """How a user gets into the group, as an instruction: "add to team", "change the user's role to"."""
    extra: dict[str, object]
    connection_app: str
    connection_external_id: str


class ProfileRow(TypedDict):
    app: str
    external_id: str
    name: str
    description: str
    attach_label: str
    """How a user gets the profile, as an instruction: "assign permission set", "assign role"."""
    activation_required: bool
    """Assigned users hold it only once they activate it (in a session, say), not all the time."""
    extra: dict[str, object]
    connection_app: str
    connection_external_id: str


class PermissionRow(TypedDict):
    """subject -[HAS_PERMISSION]-> target. Keyed on permission and extra, so one subject can hold several
    permissions (or several grants of one permission, such as two share rows) on one target."""

    subject_kind: SubjectKind
    subject_app: str
    subject_external_id: str
    target_kind: TargetKind
    target_external_id: str
    permission: str
    effect: str
    extra: dict[str, object]


class MemberOfRow(TypedDict):
    member_kind: MemberKind
    member_app: str
    member_external_id: str
    container_kind: ContainerKind
    container_app: str
    container_external_id: str


class AssignedProfileRow(TypedDict):
    subject_kind: Literal["identity", "group"]
    subject_app: str
    subject_external_id: str
    profile_app: str
    profile_external_id: str
    expiration_date: str | None


class ManagerOfRow(TypedDict):
    manager_app: str
    manager_external_id: str
    report_app: str
    report_external_id: str


class InheritsAccessRow(TypedDict):
    """Access to a child scope's records follows access to the parent record (``field`` points at it)."""

    child_scope_external_id: str
    parent_scope_external_id: str
    field: str


def json_property(value: dict[str, object]) -> str:
    """Serialize extra payloads as JSON text (ArcadeDB Cypher refuses map properties)."""
    return json.dumps(value)


def scope_external_id(connection: ConnectionRef, type_name: str) -> str:
    """Return a connection-scoped Scope id."""
    return f"{connection['app']}:{connection['external_id']}:{type_name}"


def _node(variable: str, kind: str, prefix: str) -> str:
    """Cypher node pattern for a kind, reading ``row.<prefix>_app`` and ``row.<prefix>_external_id``."""
    label = _LABEL_BY_KIND[kind]
    if kind in _KINDS_MATCHED_BY_APP:
        return f"({variable}:{label} {{app: row.{prefix}_app, external_id: row.{prefix}_external_id}})"
    return f"({variable}:{label} {{external_id: row.{prefix}_external_id}})"


def _with_json_extra(rows: list[TypedDict]) -> list[dict[str, object]]:
    return [{**row, "extra": json_property(row["extra"])} for row in rows]  # type: ignore[arg-type]


async def _run_batched_query(query: str, rows: list[object], *, batch_size: int = BATCH_SIZE) -> None:
    for start in range(0, len(rows), batch_size):
        await graph_query(query, {"rows": rows[start : start + batch_size]})


def _by_kinds(rows: list[TypedDict], *keys: str) -> dict[tuple[str, ...], list[TypedDict]]:
    grouped: dict[tuple[str, ...], list[TypedDict]] = defaultdict(list)
    for row in rows:
        grouped[tuple(row[key] for key in keys)].append(row)  # type: ignore[literal-required]
    return grouped


async def merge_tenants(rows: list[TenantRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (t:Tenant {external_id: row.external_id})
    SET t.name = row.name
    """
    await _run_batched_query(query, rows)


async def merge_app_connections(rows: list[AppConnectionRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (c:AppConnection {app: row.app, external_id: row.external_id})
    SET c.name = row.name, c.extra = row.extra
    """
    await _run_batched_query(query, _with_json_extra(rows))


async def merge_connections_belong_to_tenants(rows: list[ConnectionTenantRow]) -> None:
    query = """
    UNWIND $rows AS row
    MATCH (c:AppConnection {app: row.app, external_id: row.connection_external_id})
    MATCH (t:Tenant {external_id: row.tenant_external_id})
    MERGE (c)-[:BELONGS_TO]->(t)
    """
    await _run_batched_query(query, rows)


async def merge_scopes(rows: list[ScopeRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (rt:Scope {external_id: row.external_id})
    SET rt.name = row.name, rt.kind = row.kind, rt.app = row.connection_app
    WITH rt, row
    MATCH (c:AppConnection {app: row.connection_app, external_id: row.connection_external_id})
    MERGE (rt)-[:BELONGS_TO]->(c)
    """
    await _run_batched_query(query, rows)


async def merge_resources(rows: list[ResourceRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (r:Resource {external_id: row.external_id})
    SET r.name = row.name, r.uri = row.uri, r.kind = row.kind, r.app = row.connection_app
    WITH r, row
    MATCH (c:AppConnection {app: row.connection_app, external_id: row.connection_external_id})
    MERGE (r)-[:BELONGS_TO]->(c)
    WITH r, row, c
    MATCH (rt:Scope {external_id: row.scope_external_id})-[:BELONGS_TO]->(c)
    MERGE (r)-[:IN_SCOPE]->(rt)
    """
    await _run_batched_query(query, rows)


async def merge_app_identities(rows: list[AppIdentityRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (i:AppIdentity {app: row.app, external_id: row.external_id})
    SET i.name = row.name, i.external = row.external, i.extra = row.extra
    WITH i, row
    MATCH (c:AppConnection {app: row.connection_app, external_id: row.connection_external_id})
    MERGE (i)-[:BELONGS_TO]->(c)
    """
    await _run_batched_query(query, _with_json_extra(rows))


def normalize_email(email: str | None) -> str | None:
    """Lowercased email, or None when it is missing or not an address."""
    normalized = (email or "").strip().lower()
    return normalized if _EMAIL_RE.fullmatch(normalized) else None


async def merge_people(rows: list[AppIdentityRow]) -> int:
    """Link written AppIdentity nodes to the Identity (person) with the same email. Returns how many have one."""
    linked = [
        {"app": row["app"], "external_id": row["external_id"], "name": row["name"], "email": email}
        for row in rows
        if (email := normalize_email(row["email"]))
    ]
    query = """
    UNWIND $rows AS row
    MERGE (i:Identity {external_id: row.email})
    ON CREATE SET i.name = row.name, i.kind = 'human'
    WITH i, row
    MATCH (app_i:AppIdentity {app: row.app, external_id: row.external_id})
    MERGE (i)-[:HAS_PROFILE]->(app_i)
    """
    await _run_batched_query(query, linked)
    return len(linked)


async def merge_groups(rows: list[GroupRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (g:Group {external_id: row.external_id})
    SET g.name = row.name, g.description = row.description, g.attach_label = row.attach_label, g.extra = row.extra
    WITH g, row
    MATCH (c:AppConnection {app: row.connection_app, external_id: row.connection_external_id})
    MERGE (g)-[:BELONGS_TO]->(c)
    """
    await _run_batched_query(query, _with_json_extra(rows))


async def merge_profiles(rows: list[ProfileRow]) -> None:
    query = """
    UNWIND $rows AS row
    MERGE (p:Profile {app: row.app, external_id: row.external_id})
    SET p.name = row.name, p.description = row.description, p.attach_label = row.attach_label,
        p.activation_required = row.activation_required, p.extra = row.extra
    WITH p, row
    MATCH (c:AppConnection {app: row.connection_app, external_id: row.connection_external_id})
    MERGE (p)-[:BELONGS_TO]->(c)
    """
    await _run_batched_query(query, _with_json_extra(rows))


async def merge_permissions(rows: list[PermissionRow]) -> None:
    """Write HAS_PERMISSION edges for any subject kind on any target kind."""
    for (subject_kind, target_kind), group in _by_kinds(rows, "subject_kind", "target_kind").items():
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("subject", subject_kind, "subject")}
        MATCH {_node("target", target_kind, "target")}
        MERGE (subject)-[hp:HAS_PERMISSION {{permission: row.permission, extra: row.extra}}]->(target)
        SET hp.effect = row.effect
        """
        await _run_batched_query(query, _with_json_extra(group))


async def merge_member_of(rows: list[MemberOfRow]) -> None:
    """Write MEMBER_OF edges: identity or group in a group, profile in a profile."""
    for (member_kind, container_kind), group in _by_kinds(rows, "member_kind", "container_kind").items():
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("member", member_kind, "member")}
        MATCH {_node("container", container_kind, "container")}
        MERGE (member)-[:MEMBER_OF]->(container)
        """
        await _run_batched_query(query, group)


async def merge_assigned_profile(rows: list[AssignedProfileRow]) -> None:
    for (subject_kind,), group in _by_kinds(rows, "subject_kind").items():
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("subject", subject_kind, "subject")}
        MATCH {_node("profile", "profile", "profile")}
        MERGE (subject)-[ap:ASSIGNED_PROFILE]->(profile)
        SET ap.expiration_date = row.expiration_date
        """
        await _run_batched_query(query, group)


async def merge_manager_of(rows: list[ManagerOfRow]) -> None:
    query = """
    UNWIND $rows AS row
    MATCH (manager:AppIdentity {app: row.manager_app, external_id: row.manager_external_id})
    MATCH (report:AppIdentity {app: row.report_app, external_id: row.report_external_id})
    MERGE (manager)-[:MANAGER_OF]->(report)
    """
    await _run_batched_query(query, rows)


async def merge_inherits_access(rows: list[InheritsAccessRow]) -> None:
    query = """
    UNWIND $rows AS row
    MATCH (child:Scope {external_id: row.child_scope_external_id})
    MATCH (parent:Scope {external_id: row.parent_scope_external_id})
    MERGE (child)-[ia:INHERITS_ACCESS_FROM {field: row.field}]->(parent)
    """
    await _run_batched_query(query, rows)
