"""App-agnostic graph writer: node and edge rows every integration emits, and the MERGE queries that write them.

An integration never writes Cypher, it only builds these rows. A row says nothing about its app or connection: one
``GraphWriter`` writes one app connection and adds both. Edge rows name their ends by kind (``identity``, ``group``,
``profile``, ``connection``, ``scope``, ``resource``) and external id, so one method handles every pair.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from common.permissions import AccessType

from integrations.graph_db import graph_query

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


class AppConnectionRow(TypedDict):
    external_id: str
    extra: dict[str, object]


class ScopeRow(TypedDict):
    external_id: str
    name: str
    kind: str


class ResourceRow(TypedDict):
    external_id: str
    name: str
    uri: str
    kind: str
    scope_external_id: str


class AppIdentityRow(TypedDict):
    external_id: str
    name: str
    external: bool
    """An outside user (guest, portal user, outside collaborator): org-wide grants on the AppConnection skip them."""
    email: str | None
    """The person's email when the app gives a trustworthy one: it links the account to their Identity."""
    extra: dict[str, object]


class GroupRow(TypedDict):
    external_id: str
    name: str
    description: str
    attach_label: str
    """How a user gets into the group, as an instruction: "add to team", "change the user's role to"."""
    extra: dict[str, object]


class ProfileRow(TypedDict):
    external_id: str
    name: str
    description: str
    attach_label: str
    """How a user gets the profile, as an instruction: "assign permission set", "assign role"."""
    activation_required: bool
    """Assigned users hold it only once they activate it (in a session, say), not all the time."""
    extra: dict[str, object]


class PermissionRow(TypedDict):
    """subject -[HAS_PERMISSION]-> target. Keyed on permission, access type and extra, so one subject can hold several
    permissions (or several grants of one permission, such as two share rows) on one target."""

    subject_kind: SubjectKind
    subject_external_id: str
    target_kind: TargetKind
    target_external_id: str
    permission: str
    access_type: AccessType
    effect: str
    """``grant``, or ``mute`` for a profile that takes the permission away."""
    extra: dict[str, object]


class MemberOfRow(TypedDict):
    member_kind: MemberKind
    member_external_id: str
    container_kind: ContainerKind
    container_external_id: str


class AssignedProfileRow(TypedDict):
    subject_kind: Literal["identity", "group"]
    subject_external_id: str
    profile_external_id: str
    expiration_date: str | None


class ManagerOfRow(TypedDict):
    """The people in one group directly manage the people in another (a role and a role right below it)."""

    manager_group_external_id: str
    report_group_external_id: str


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


def normalize_email(email: str | None) -> str | None:
    """Lowercased email, or None when it is missing or not an address."""
    normalized = (email or "").strip().lower()
    return normalized if _EMAIL_RE.fullmatch(normalized) else None


def _node(variable: str, kind: str, id_field: str) -> str:
    """Cypher node pattern for a kind, matched on ``row.<id_field>``."""
    label = _LABEL_BY_KIND[kind]
    if kind in _KINDS_MATCHED_BY_APP:
        return f"({variable}:{label} {{app: row.app, external_id: row.{id_field}}})"
    return f"({variable}:{label} {{external_id: row.{id_field}}})"


def _by_kinds[Row: Mapping[str, Any]](rows: Sequence[Row], *keys: str) -> dict[tuple[str, ...], list[Row]]:
    grouped: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    for row in rows:
        grouped[tuple(row[key] for key in keys)].append(row)
    return grouped


class GraphWriter:
    """Writes one app connection's nodes and edges to the current tenant database."""

    def __init__(self, connection: ConnectionRef) -> None:
        self.connection = connection

    async def _write(self, query: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Run ``query`` over the rows in batches. Each row also gets ``app`` and ``connection_external_id``, and its
        ``extra`` as JSON text."""
        written = [
            {
                **row,
                **({"extra": json_property(row["extra"])} if "extra" in row else {}),
                "app": self.connection["app"],
                "connection_external_id": self.connection["external_id"],
            }
            for row in rows
        ]
        for start in range(0, len(written), BATCH_SIZE):
            await graph_query(query, {"rows": written[start : start + BATCH_SIZE]})

    async def _write_nodes(self, kind: str, rows: Sequence[Mapping[str, Any]], *properties: str) -> None:
        """Merge nodes of a kind with these properties, each belonging to the connection."""
        assignments = ", ".join(f"n.{name} = row.{name}" for name in properties)
        query = f"""
        UNWIND $rows AS row
        MERGE {_node("n", kind, "external_id")}
        SET n.app = row.app, {assignments}
        WITH n, row
        MATCH {_node("c", "connection", "connection_external_id")}
        MERGE (n)-[:BELONGS_TO]->(c)
        """
        await self._write(query, rows)

    async def merge_connection(self, row: AppConnectionRow, *, tenant_id: str, tenant_name: str) -> None:
        query = f"""
        UNWIND $rows AS row
        MERGE (t:Tenant {{external_id: row.tenant_id}})
        SET t.name = row.tenant_name
        MERGE {_node("c", "connection", "external_id")}
        SET c.name = row.app, c.extra = row.extra
        MERGE (c)-[:BELONGS_TO]->(t)
        """
        await self._write(query, [{**row, "tenant_id": tenant_id, "tenant_name": tenant_name}])

    async def merge_identities(self, rows: list[AppIdentityRow]) -> None:
        """Write accounts, then link each one to the Identity (person) with the same email."""
        await self._write_nodes("identity", rows, "name", "external", "extra")
        people = [
            {"external_id": row["external_id"], "name": row["name"], "email": email}
            for row in rows
            if (email := normalize_email(row["email"]))
        ]
        query = f"""
        UNWIND $rows AS row
        MERGE (person:Identity {{external_id: row.email}})
        ON CREATE SET person.name = row.name, person.kind = 'human'
        WITH person, row
        MATCH {_node("account", "identity", "external_id")}
        MERGE (person)-[:HAS_PROFILE]->(account)
        """
        await self._write(query, people)

    async def merge_groups(self, rows: list[GroupRow]) -> None:
        await self._write_nodes("group", rows, "name", "description", "attach_label", "extra")

    async def merge_profiles(self, rows: list[ProfileRow]) -> None:
        await self._write_nodes("profile", rows, "name", "description", "attach_label", "activation_required", "extra")

    async def merge_scopes(self, rows: list[ScopeRow]) -> None:
        await self._write_nodes("scope", rows, "name", "kind")

    async def merge_resources(self, rows: list[ResourceRow]) -> None:
        await self._write_nodes("resource", rows, "name", "uri", "kind")
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("resource", "resource", "external_id")}
        MATCH {_node("scope", "scope", "scope_external_id")}
        MERGE (resource)-[:IN_SCOPE]->(scope)
        """
        await self._write(query, rows)

    async def merge_permissions(self, rows: list[PermissionRow]) -> None:
        """HAS_PERMISSION edges for any subject kind on any target kind."""
        for (subject_kind, target_kind), group in _by_kinds(rows, "subject_kind", "target_kind").items():
            query = f"""
            UNWIND $rows AS row
            MATCH {_node("subject", subject_kind, "subject_external_id")}
            MATCH {_node("target", target_kind, "target_external_id")}
            MERGE (subject)-[hp:HAS_PERMISSION {{
                permission: row.permission, access_type: row.access_type, extra: row.extra
            }}]->(target)
            SET hp.effect = row.effect
            """
            await self._write(query, group)

    async def merge_member_of(self, rows: list[MemberOfRow]) -> None:
        """MEMBER_OF edges: identity or group in a group, profile in a profile."""
        for (member_kind, container_kind), group in _by_kinds(rows, "member_kind", "container_kind").items():
            query = f"""
            UNWIND $rows AS row
            MATCH {_node("member", member_kind, "member_external_id")}
            MATCH {_node("container", container_kind, "container_external_id")}
            MERGE (member)-[:MEMBER_OF]->(container)
            """
            await self._write(query, group)

    async def merge_assigned_profiles(self, rows: list[AssignedProfileRow]) -> None:
        for (subject_kind,), group in _by_kinds(rows, "subject_kind").items():
            query = f"""
            UNWIND $rows AS row
            MATCH {_node("subject", subject_kind, "subject_external_id")}
            MATCH {_node("profile", "profile", "profile_external_id")}
            MERGE (subject)-[ap:ASSIGNED_PROFILE]->(profile)
            SET ap.expiration_date = row.expiration_date
            """
            await self._write(query, group)

    async def merge_manager_of(self, rows: list[ManagerOfRow]) -> None:
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("manager", "group", "manager_group_external_id")}
        MATCH {_node("report", "group", "report_group_external_id")}
        MERGE (manager)-[:MANAGER_OF]->(report)
        """
        await self._write(query, rows)

    async def merge_inherits_access(self, rows: list[InheritsAccessRow]) -> None:
        query = f"""
        UNWIND $rows AS row
        MATCH {_node("child", "scope", "child_scope_external_id")}
        MATCH {_node("parent", "scope", "parent_scope_external_id")}
        MERGE (child)-[:INHERITS_ACCESS_FROM {{field: row.field}}]->(parent)
        """
        await self._write(query, rows)
