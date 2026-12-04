"""Salesforce setup access → Scope nodes (kind setup_entity) and Profile HAS_PERMISSION edges.

SetupEntityAccess says which profiles and permission sets may use an app, an Apex class, a Visualforce page,
a custom permission or a connected app. Each such entity becomes one Scope; each grant one edge with
permission ``enabled``. Tab visibility (PermissionSetTabSetting) is left out: it only shows or hides tabs.
"""

from __future__ import annotations

import logging
from typing import Any

from common.graph_schema import SCOPE_KIND_SETUP_ENTITY
from common.permissions import PERMISSION_ENABLED
from simple_salesforce import Salesforce
from simple_salesforce.exceptions import SalesforceError

from integrations.salesforce.client import query_all
from integrations.salesforce.ingestion.permissions import (
    fetch_muting_profile_ids,
    fetch_profile_id_by_hidden_permission_set,
    permission_effect,
    remap_parent_to_profile,
)
from integrations.salesforce.ingestion.shared import (
    SALESFORCE_APP,
    ConnectionRef,
    ProfilePermissionEdgeRow,
    ScopeRow,
    merge_profile_permissions,
    merge_scopes,
    scope_external_id,
)
from integrations.salesforce.models import build_setup_permission_extra

logger = logging.getLogger(__name__)

_SETUP_ENTITY_ACCESS_SOQL = "SELECT ParentId, SetupEntityId, SetupEntityType FROM SetupEntityAccess"

# Entity type -> (SOQL returning Id and Name for every entity of the type, use Tooling API).
_NAME_SOQL_BY_TYPE: dict[str, tuple[str, bool]] = {
    "TabSet": ("SELECT ApplicationId Id, Label Name FROM AppMenuItem WHERE Type = 'TabSet'", False),
    "ApexClass": ("SELECT Id, Name FROM ApexClass", False),
    "ApexPage": ("SELECT Id, Name FROM ApexPage", False),
    "CustomPermission": ("SELECT Id, MasterLabel Name FROM CustomPermission", False),
    "ConnectedApplication": ("SELECT Id, Name FROM ConnectedApplication", False),
    "ExternalClientApplication": ("SELECT Id, MasterLabel Name FROM ExternalClientApplication", True),
}


def setup_entity_scope_id(connection: ConnectionRef, entity_type: str, entity_id: str) -> str:
    # Prefixed so a setup entity can never collide with an SObject-named scope.
    return scope_external_id(connection, f"setup:{entity_type}:{entity_id}")


def _rows(sf: Salesforce, soql: str, *, tooling: bool) -> list[dict[str, Any]]:
    if not tooling:
        return query_all(sf, soql)
    result = sf.toolingexecute("query/?q=" + soql.replace(" ", "+"))
    return list(result.get("records", [])) if isinstance(result, dict) else []


def fetch_entity_names(sf: Salesforce, entity_types: set[str]) -> dict[str, str]:
    """Entity Id -> display name, for the types that have a name source; others keep their Id as name."""
    names: dict[str, str] = {}
    for entity_type in sorted(entity_types):
        source = _NAME_SOQL_BY_TYPE.get(entity_type)
        if source is None:
            continue
        soql, tooling = source
        try:
            rows = _rows(sf, soql, tooling=tooling)
        except SalesforceError as exc:
            logger.warning("setup_entity_names_skip type=%s error=%s", entity_type, exc)
            continue
        for row in rows:
            if row.get("Id") and row.get("Name"):
                names[str(row["Id"])[:15]] = str(row["Name"])
    return names


def build_setup_access(
    rows: list[dict[str, Any]],
    *,
    connection: ConnectionRef,
    names: dict[str, str],
    muting_profile_ids: set[str],
) -> tuple[list[ScopeRow], list[ProfilePermissionEdgeRow]]:
    scopes: dict[str, ScopeRow] = {}
    edges: list[ProfilePermissionEdgeRow] = []
    for row in rows:
        entity_type = str(row.get("SetupEntityType") or "")
        entity_id = str(row.get("SetupEntityId") or "")
        if not entity_type or not entity_id:
            continue
        scope_id = setup_entity_scope_id(connection, entity_type, entity_id)
        name = names.get(entity_id[:15], entity_id)
        scopes.setdefault(
            scope_id,
            ScopeRow(
                external_id=scope_id,
                name=f"{entity_type}: {name}",
                kind=SCOPE_KIND_SETUP_ENTITY,
                connection_app=connection["app"],
                connection_external_id=connection["external_id"],
            ),
        )
        profile_id = str(row["ParentId"])
        edges.append(
            ProfilePermissionEdgeRow(
                profile_external_id=profile_id,
                profile_app=SALESFORCE_APP,
                resource_external_id=scope_id,
                permission=PERMISSION_ENABLED,
                effect=permission_effect(profile_id, muting_profile_ids),
                extra=build_setup_permission_extra(entity_type=entity_type, entity_id=entity_id),
            )
        )
    return list(scopes.values()), edges


async def ingest_setup_access(sf: Salesforce, *, connection: ConnectionRef) -> None:
    rows = remap_parent_to_profile(
        query_all(sf, _SETUP_ENTITY_ACCESS_SOQL),
        fetch_profile_id_by_hidden_permission_set(sf),
    )
    names = fetch_entity_names(sf, {str(row.get("SetupEntityType")) for row in rows})
    scopes, edges = build_setup_access(
        rows,
        connection=connection,
        names=names,
        muting_profile_ids=fetch_muting_profile_ids(sf),
    )
    await merge_scopes(scopes)
    await merge_profile_permissions(edges)
    logger.info("merged_setup_access scopes=%s edges=%s", len(scopes), len(edges))
