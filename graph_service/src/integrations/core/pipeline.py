"""App-agnostic ingestion pipeline: one method per access pattern, run in a fixed order.

An integration subclasses ``AppIngestion`` and implements the patterns its app has; every method it leaves alone
returns nothing. The pipeline writes all graph data, so an app only reads its API and returns rows, and a new app
that has, say, org-wide access only implements ``org_wide_grants``.

Order: tenant and connection → catalog (identities, groups, profiles, scopes, resources) → structure (memberships,
profile assignments, reporting lines) → grants (profile grants, org-wide grants, inherited access, resource access
with ownership and manager visibility).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Self

from common.permissions import ACCESS_ALL_RECORDS, ACCESS_RECORD, PERMISSION_ALL, PERMISSION_EFFECT_GRANT

from integrations.core.graph_writer import (
    AppConnectionRow,
    AppIdentityRow,
    AssignedProfileRow,
    ConnectionRef,
    GraphWriter,
    GroupRow,
    InheritsAccessRow,
    ManagerOfRow,
    MemberKind,
    MemberOfRow,
    PermissionRow,
    ProfileRow,
    ResourceRow,
    ScopeRow,
    TargetKind,
)

logger = logging.getLogger(__name__)


@dataclass
class IngestionContext:
    """What the pipeline has written so far, for the steps after it."""

    tenant_id: str
    connection: ConnectionRef
    identity_ids: set[str] = field(default_factory=set)
    group_ids: set[str] = field(default_factory=set)
    resource_kind_by_id: dict[str, str] = field(default_factory=dict)
    managers_by_report: dict[str, set[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class OrgWideGrant:
    """Everyone in the app except external identities holds this: written as AppConnection -[HAS_PERMISSION]-> target.

    On a scope it covers every record of the scope.
    """

    target_kind: TargetKind
    target_external_id: str
    permission: str
    extra: dict[str, object]
    effect: str = PERMISSION_EFFECT_GRANT


@dataclass(frozen=True)
class Ownership:
    """The owner of a resource holds every permission on it: written as owner -[HAS_PERMISSION {all}]-> resource."""

    owner_kind: MemberKind
    owner_external_id: str
    resource_external_id: str
    extra: dict[str, object]


@dataclass
class ResourceAccess:
    """Who can reach which resources: grants on resources (shares, collaborators), owners, the resources they name,
    and identities or groups first seen as grant subjects (inactive users, say)."""

    resources: list[ResourceRow] = field(default_factory=list)
    grants: list[PermissionRow] = field(default_factory=list)
    owners: list[Ownership] = field(default_factory=list)
    identities: list[AppIdentityRow] = field(default_factory=list)
    groups: list[GroupRow] = field(default_factory=list)


def config_str(config: dict[str, Any], key: str) -> str | None:
    """A text value of an ``app_integrations`` config, or None when it is missing or blank."""
    return str(config.get(key) or "").strip() or None


class AppIngestion(ABC):
    """One app connection's ingestion. Implement ``from_config``, ``connection`` and the patterns the app has, then
    list the class in ``integrations.apps``."""

    app: str
    """The app's name: ``app_integrations.app_name`` and the ``app`` property of its nodes."""

    @classmethod
    @abstractmethod
    def from_config(cls, config: dict[str, Any]) -> Self | None:
        """Connect to the app with its ``app_integrations`` config, or None when the config is incomplete."""

    @abstractmethod
    async def connection(self) -> AppConnectionRow:
        """The app connection (org, installation); its ``extra`` holds connection-wide policy."""

    # Catalog
    async def identities(self, ctx: IngestionContext) -> list[AppIdentityRow]:
        return []

    async def groups(self, ctx: IngestionContext) -> list[GroupRow]:
        return []

    async def profiles(self, ctx: IngestionContext) -> list[ProfileRow]:
        """Bundles of permissions that are assigned (roles, profiles, permission sets and their groups)."""
        return []

    async def scopes(self, ctx: IngestionContext) -> list[ScopeRow]:
        return []

    async def resources(self, ctx: IngestionContext) -> list[ResourceRow]:
        return []

    # Structure
    async def memberships(self, ctx: IngestionContext) -> list[MemberOfRow]:
        """Identity or group in a group (direct, derived or nested), profile in a profile."""
        return []

    async def profile_assignments(self, ctx: IngestionContext) -> list[AssignedProfileRow]:
        return []

    async def reporting_lines(self, ctx: IngestionContext) -> list[ManagerOfRow]:
        """Every manager above each report (not only the direct one)."""
        return []

    # Grants
    async def profile_grants(self, ctx: IngestionContext) -> list[PermissionRow]:
        """What each profile gives, on scopes."""
        return []

    async def org_wide_grants(self, ctx: IngestionContext) -> list[OrgWideGrant]:
        return []

    async def inherited_access(self, ctx: IngestionContext) -> list[InheritsAccessRow]:
        """Scopes whose records take their access from a parent record."""
        return []

    async def resource_access(self, ctx: IngestionContext) -> ResourceAccess:
        return ResourceAccess()

    def manager_visibility(self, grant: PermissionRow, *, resource_kind: str) -> dict[str, object] | None:
        """Extra for the edge every manager of ``grant``'s identity gets on the same resource (same permission), or
        None if managers get nothing from it. Called for identity grants on resources, owners included."""
        return None

    async def finish(self, ctx: IngestionContext) -> None:
        """Work after the graph is written (caches, say)."""
        return None


def ownership_grant(owner: Ownership) -> PermissionRow:
    return PermissionRow(
        subject_kind=owner.owner_kind,
        subject_external_id=owner.owner_external_id,
        target_kind="resource",
        target_external_id=owner.resource_external_id,
        permission=PERMISSION_ALL,
        access_type=ACCESS_RECORD,
        effect=PERMISSION_EFFECT_GRANT,
        extra=owner.extra,
    )


def org_wide_grant(connection: ConnectionRef, grant: OrgWideGrant) -> PermissionRow:
    return PermissionRow(
        subject_kind="connection",
        subject_external_id=connection["external_id"],
        target_kind=grant.target_kind,
        target_external_id=grant.target_external_id,
        permission=grant.permission,
        access_type=ACCESS_ALL_RECORDS if grant.target_kind == "scope" else ACCESS_RECORD,
        effect=grant.effect,
        extra=grant.extra,
    )


def manager_grants(app: AppIngestion, grants: list[PermissionRow], ctx: IngestionContext) -> list[PermissionRow]:
    """Managers get what the app's ``manager_visibility`` says on their reports' resources."""
    derived: list[PermissionRow] = []
    for grant in grants:
        if grant["subject_kind"] != "identity" or grant["target_kind"] != "resource":
            continue
        managers = ctx.managers_by_report.get(grant["subject_external_id"])
        if not managers:
            continue
        extra = app.manager_visibility(
            grant, resource_kind=ctx.resource_kind_by_id.get(grant["target_external_id"], "")
        )
        if extra is None:
            continue
        for manager_id in sorted(managers):
            derived.append(PermissionRow(**{**grant, "subject_external_id": manager_id, "extra": extra}))
    return derived


async def _add_identities(graph: GraphWriter, ctx: IngestionContext, rows: list[AppIdentityRow]) -> None:
    await graph.merge_identities(rows)
    ctx.identity_ids |= {row["external_id"] for row in rows}


async def _add_groups(graph: GraphWriter, ctx: IngestionContext, rows: list[GroupRow]) -> None:
    await graph.merge_groups(rows)
    ctx.group_ids |= {row["external_id"] for row in rows}


async def _add_resources(graph: GraphWriter, ctx: IngestionContext, rows: list[ResourceRow]) -> None:
    await graph.merge_resources(rows)
    ctx.resource_kind_by_id |= {row["external_id"]: row["kind"] for row in rows}


async def _write_catalog(app: AppIngestion, graph: GraphWriter, ctx: IngestionContext) -> None:
    """Every node an edge can start or end at."""
    identities = await app.identities(ctx)
    await _add_identities(graph, ctx, identities)
    groups = await app.groups(ctx)
    await _add_groups(graph, ctx, groups)
    profiles = await app.profiles(ctx)
    await graph.merge_profiles(profiles)
    scopes = await app.scopes(ctx)
    await graph.merge_scopes(scopes)
    resources = await app.resources(ctx)
    await _add_resources(graph, ctx, resources)
    logger.info(
        "catalog app=%s identities=%s groups=%s profiles=%s scopes=%s resources=%s",
        app.app,
        len(identities),
        len(groups),
        len(profiles),
        len(scopes),
        len(resources),
    )


async def _write_structure(app: AppIngestion, graph: GraphWriter, ctx: IngestionContext) -> None:
    """How identities, groups and profiles relate to each other."""
    memberships = await app.memberships(ctx)
    await graph.merge_member_of(memberships)
    assignments = await app.profile_assignments(ctx)
    await graph.merge_assigned_profiles(assignments)
    reporting_lines = await app.reporting_lines(ctx)
    await graph.merge_manager_of(reporting_lines)
    for line in reporting_lines:
        ctx.managers_by_report.setdefault(line["report_external_id"], set()).add(line["manager_external_id"])
    logger.info(
        "structure app=%s member_of=%s assigned_profile=%s manager_of=%s",
        app.app,
        len(memberships),
        len(assignments),
        len(reporting_lines),
    )


async def _write_scope_access(app: AppIngestion, graph: GraphWriter, ctx: IngestionContext) -> None:
    """What profiles and the whole org hold, and which scopes inherit access."""
    profile_grants = await app.profile_grants(ctx)
    await graph.merge_permissions(profile_grants)
    org_wide = [org_wide_grant(ctx.connection, grant) for grant in await app.org_wide_grants(ctx)]
    await graph.merge_permissions(org_wide)
    inherited = await app.inherited_access(ctx)
    await graph.merge_inherits_access(inherited)
    logger.info(
        "scope_access app=%s profile=%s org_wide=%s inherits_access=%s",
        app.app,
        len(profile_grants),
        len(org_wide),
        len(inherited),
    )


async def _write_resource_access(app: AppIngestion, graph: GraphWriter, ctx: IngestionContext) -> None:
    """Who can reach each resource: grants, owners and managers, after the nodes they name."""
    access = await app.resource_access(ctx)
    await _add_identities(graph, ctx, access.identities)
    await _add_groups(graph, ctx, access.groups)
    await _add_resources(graph, ctx, access.resources)
    grants = access.grants + [ownership_grant(owner) for owner in access.owners]
    managed = manager_grants(app, grants, ctx)
    await graph.merge_permissions(grants + managed)
    logger.info("resource_access app=%s grants=%s manager=%s", app.app, len(grants), len(managed))


async def run_ingestion(
    app: AppIngestion, *, tenant_id: str, tenant_name: str, skip_resource_access: bool = False
) -> IngestionContext:
    """Run every pattern of ``app`` in order and write the graph.

    ``skip_resource_access`` leaves out who can reach each resource, the slowest step, for a quick partial graph.
    """
    connection_row = await app.connection()
    ctx = IngestionContext(
        tenant_id=tenant_id, connection=ConnectionRef(app=app.app, external_id=connection_row["external_id"])
    )
    graph = GraphWriter(ctx.connection)
    await graph.merge_connection(connection_row, tenant_id=tenant_id, tenant_name=tenant_name)
    await _write_catalog(app, graph, ctx)
    await _write_structure(app, graph, ctx)
    await _write_scope_access(app, graph, ctx)
    if not skip_resource_access:
        await _write_resource_access(app, graph, ctx)
    await app.finish(ctx)
    return ctx
