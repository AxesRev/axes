"""Salesforce org ingestion: the Salesforce implementation of each access pattern.

The pipeline in ``integrations.core.pipeline`` runs the steps and writes the graph; this class only reads the org
and maps it to rows.
"""

from __future__ import annotations

import logging

from simple_salesforce import Salesforce

from integrations.core.graph_writer import (
    AppConnectionRow,
    AppIdentityRow,
    AssignedProfileRow,
    GroupRow,
    InheritsAccessRow,
    ManagerOfRow,
    MemberOfRow,
    PermissionRow,
    ProfileRow,
    ScopeRow,
)
from integrations.core.pipeline import AppIngestion, IngestionContext, OrgWideGrant, ResourceAccess, run_ingestion
from integrations.salesforce.client import make_salesforce_client
from integrations.salesforce.ingestion.assignments import fetch_assignment_rows
from integrations.salesforce.ingestion.field_schema import cache_field_schema
from integrations.salesforce.ingestion.groups import fetch_group_member_rows, fetch_group_rows
from integrations.salesforce.ingestion.master_detail import fetch_inherits_access_rows
from integrations.salesforce.ingestion.org_connection import fetch_connection_row
from integrations.salesforce.ingestion.org_wide_defaults import (
    build_org_wide_default_edges,
    fetch_internal_sharing_models,
)
from integrations.salesforce.ingestion.permissions import fetch_object_permission_grants
from integrations.salesforce.ingestion.profiles import fetch_profile_member_rows, fetch_profile_rows
from integrations.salesforce.ingestion.record_access import fetch_record_access
from integrations.salesforce.ingestion.resources import fetch_object_scope_rows
from integrations.salesforce.ingestion.roles import fetch_manager_of_rows, fetch_role_group_member_rows
from integrations.salesforce.ingestion.setup_access import fetch_setup_access
from integrations.salesforce.ingestion.shared import SALESFORCE_APP
from integrations.salesforce.ingestion.system_permissions import fetch_system_permissions
from integrations.salesforce.ingestion.users import fetch_identity_rows
from integrations.salesforce.models import build_hierarchy_permission_extra
from integrations.salesforce.settings import get_salesforce_settings

logger = logging.getLogger(__name__)


class SalesforceIngestion(AppIngestion):
    app = SALESFORCE_APP

    def __init__(self, sf: Salesforce, *, skip_record_access: bool = False) -> None:
        self.sf = sf
        self.skip_record_access = skip_record_access
        self.scopes_by_name: dict[str, str] = {}
        self.sharing_models: dict[str, str] = {}
        self._setup_grants: list[PermissionRow] = []
        self._system_grants: list[PermissionRow] = []

    async def connection(self, ctx: IngestionContext) -> AppConnectionRow:
        return fetch_connection_row(self.sf)

    async def identities(self, ctx: IngestionContext) -> list[AppIdentityRow]:
        return await fetch_identity_rows(self.sf, connection=ctx.connection)

    async def groups(self, ctx: IngestionContext) -> list[GroupRow]:
        return fetch_group_rows(self.sf, connection=ctx.connection)

    async def profiles(self, ctx: IngestionContext) -> list[ProfileRow]:
        return fetch_profile_rows(self.sf, connection=ctx.connection)

    async def scopes(self, ctx: IngestionContext) -> list[ScopeRow]:
        """Objects, system permissions and setup entities (apps, Apex classes, pages, ...)."""
        objects = fetch_object_scope_rows(self.sf, connection=ctx.connection)
        self.scopes_by_name = {row["name"]: row["external_id"] for row in objects}
        system_scopes, self._system_grants = fetch_system_permissions(self.sf, connection=ctx.connection)
        setup_scopes, self._setup_grants = fetch_setup_access(self.sf, connection=ctx.connection)
        return objects + system_scopes + setup_scopes

    async def memberships(self, ctx: IngestionContext) -> list[MemberOfRow]:
        """Public group and queue members, role groups, permission sets in permission set groups."""
        return (
            fetch_group_member_rows(self.sf, known_user_ids=ctx.identity_ids, known_group_ids=ctx.group_ids)
            + fetch_role_group_member_rows(self.sf)
            + fetch_profile_member_rows(self.sf)
        )

    async def profile_assignments(self, ctx: IngestionContext) -> list[AssignedProfileRow]:
        return fetch_assignment_rows(self.sf)

    async def reporting_lines(self, ctx: IngestionContext) -> list[ManagerOfRow]:
        """The role hierarchy: users in a role manage everyone in the roles below it."""
        return fetch_manager_of_rows(self.sf)

    async def profile_grants(self, ctx: IngestionContext) -> list[PermissionRow]:
        object_grants = fetch_object_permission_grants(self.sf, scopes_by_name=self.scopes_by_name)
        return object_grants + self._system_grants + self._setup_grants

    async def org_wide_grants(self, ctx: IngestionContext) -> list[OrgWideGrant]:
        """Org-wide defaults: Public Read Only, Read/Write or Full Access on every record of an object."""
        self.sharing_models = fetch_internal_sharing_models(self.sf, sorted(self.scopes_by_name))
        return build_org_wide_default_edges(self.sharing_models, scopes_by_name=self.scopes_by_name)

    async def inherited_access(self, ctx: IngestionContext) -> list[InheritsAccessRow]:
        """Master-detail children (Controlled by Parent) inherit access from the parent record."""
        return fetch_inherits_access_rows(
            self.sf, sharing_models=self.sharing_models, scopes_by_name=self.scopes_by_name
        )

    async def resource_access(self, ctx: IngestionContext) -> ResourceAccess:
        """Share rows (manual, sharing rules, teams, ...) and owners of every record."""
        if self.skip_record_access:
            return ResourceAccess()
        return await fetch_record_access(
            self.sf,
            connection=ctx.connection,
            scopes_by_name=self.scopes_by_name,
            known_identity_ids=ctx.identity_ids,
            known_group_ids=ctx.group_ids,
        )

    def manager_visibility(self, grant: PermissionRow, *, resource_kind: str) -> dict[str, object] | None:
        """Managers in the role hierarchy get a user's own record access (owned or shared to them).

        Salesforce writes no Share rows for this. "Grant Access Using Hierarchies" is always on for standard objects
        and a per-object setting the API does not expose for custom objects, so only standard objects count.
        """
        if grant["extra"].get("access_type") != "record" or resource_kind.endswith("__c"):
            return None
        return build_hierarchy_permission_extra(
            record_id=grant["target_external_id"],
            access_level=grant["permission"],
            via_user_id=grant["subject_external_id"],
        )

    async def finish(self, ctx: IngestionContext) -> None:
        await cache_field_schema(self.sf, tenant_id=ctx.tenant_id)


async def fetch_org(
    *,
    tenant_id: str,
    tenant_name: str,
    org_id: str,
    integration_username: str,
    skip_record_access: bool = False,
) -> None:
    """Fetch one Salesforce org and write all graph data."""
    sf: Salesforce = make_salesforce_client(username=integration_username, settings=get_salesforce_settings())
    salesforce_org_id = str(sf.query("SELECT Id FROM Organization LIMIT 1")["records"][0]["Id"])
    if org_id != salesforce_org_id:
        logger.warning(
            "salesforce_org_id_mismatch config=%s api=%s tenant_id=%s",
            org_id,
            salesforce_org_id,
            tenant_id,
        )
    await run_ingestion(
        SalesforceIngestion(sf, skip_record_access=skip_record_access),
        tenant_id=tenant_id,
        tenant_name=tenant_name,
    )
    logger.info(
        "fetch_complete tenant_id=%s salesforce_org_id=%s username=%s",
        tenant_id,
        salesforce_org_id,
        integration_username,
    )
