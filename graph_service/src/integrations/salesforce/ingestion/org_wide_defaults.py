"""Salesforce org-wide defaults → All Internal Users -[:HAS_PERMISSION]-> Scope edges.

An object whose internal org-wide default is Public Read Only, Public Read/Write or Public Full Access gives every
internal user that level on every record. The graph shows it as one edge from the All Internal Users group to the
object's Scope, with access_type ``all_records``. Private objects get no edge; ControlledByParent objects inherit
from their parent (see master_detail).
"""

from __future__ import annotations

import logging

from common.permissions import PERMISSION_ALL, PERMISSION_EDIT, PERMISSION_EFFECT_GRANT, PERMISSION_READ
from simple_salesforce import Salesforce

from integrations.salesforce.client import query_all
from integrations.salesforce.ingestion.shared import GroupScopePermissionEdgeRow, merge_group_scope_permissions
from integrations.salesforce.models import build_org_wide_default_extra
from integrations.salesforce.share_objects import validate_sobject_api_name

logger = logging.getLogger(__name__)

_ORGANIZATION_GROUP_SOQL = "SELECT Id FROM Group WHERE Type = 'Organization'"
_SHARING_MODEL_BATCH = 200

# Public Read/Write is one level, like an Edit share; Public Full Access adds delete and transfer, like an owner.
PERMISSION_BY_SHARING_MODEL: dict[str, str] = {
    "Read": PERMISSION_READ,
    "ReadWrite": PERMISSION_EDIT,
    "ReadWriteTransfer": PERMISSION_EDIT,
    "FullAccess": PERMISSION_ALL,
}


def fetch_internal_sharing_models(sf: Salesforce, sobjects: list[str]) -> dict[str, str]:
    """SObject -> InternalSharingModel (Private, Read, ReadWrite, ControlledByParent, ...).

    EntityDefinition does not filter reliably on the sharing model, so this reads it per object name.
    """
    models: dict[str, str] = {}
    names = [validate_sobject_api_name(name) for name in sobjects]
    for start in range(0, len(names), _SHARING_MODEL_BATCH):
        batch = names[start : start + _SHARING_MODEL_BATCH]
        in_clause = ", ".join(f"'{name}'" for name in batch)
        soql = (
            "SELECT QualifiedApiName, InternalSharingModel FROM EntityDefinition "  # nosec B608
            "WHERE QualifiedApiName IN (" + in_clause + ")"
        )
        for row in query_all(sf, soql):
            if row.get("InternalSharingModel"):
                models[str(row["QualifiedApiName"])] = str(row["InternalSharingModel"])
    return models


def build_org_wide_default_edges(
    sharing_models: dict[str, str],
    *,
    scopes_by_name: dict[str, str],
    organization_group_id: str,
) -> list[GroupScopePermissionEdgeRow]:
    edges: list[GroupScopePermissionEdgeRow] = []
    for sobject, sharing_model in sorted(sharing_models.items()):
        permission = PERMISSION_BY_SHARING_MODEL.get(sharing_model)
        scope_id = scopes_by_name.get(sobject)
        if permission is None or scope_id is None:
            continue
        edges.append(
            GroupScopePermissionEdgeRow(
                group_external_id=organization_group_id,
                scope_external_id=scope_id,
                permission=permission,
                effect=PERMISSION_EFFECT_GRANT,
                extra=build_org_wide_default_extra(sharing_model),
            )
        )
    return edges


async def ingest_org_wide_defaults(sf: Salesforce, *, scopes_by_name: dict[str, str]) -> dict[str, str]:
    """Write org-wide default edges and return every object's sharing model for later steps."""
    sharing_models = fetch_internal_sharing_models(sf, sorted(scopes_by_name))
    groups = query_all(sf, _ORGANIZATION_GROUP_SOQL)
    if not groups:
        logger.warning("org_wide_defaults_skip reason=no_organization_group")
        return sharing_models
    edges = build_org_wide_default_edges(
        sharing_models,
        scopes_by_name=scopes_by_name,
        organization_group_id=str(groups[0]["Id"]),
    )
    await merge_group_scope_permissions(edges)
    logger.info("merged_org_wide_defaults objects=%s edges=%s", len(sharing_models), len(edges))
    return sharing_models
