"""Grant ways from Salesforce's own sharing rules."""

from __future__ import annotations

import json
import logging
from typing import Any

from common.permissions import ACCESS_RECORD, PERMISSION_ALL, PERMISSION_DELETE, PERMISSION_EDIT, PERMISSION_READ
from examples.react_agent.grant_ways import GrantWay
from examples.react_agent.graph_db import read_graph

logger = logging.getLogger(__name__)

# The record access levels that give each permission: a manager of the owner ("all") can read and edit too.
_LEVELS_GIVING: dict[str, list[str]] = {
    PERMISSION_READ: [PERMISSION_READ, PERMISSION_EDIT, PERMISSION_ALL],
    PERMISSION_EDIT: [PERMISSION_EDIT, PERMISSION_ALL],
    PERMISSION_DELETE: [PERMISSION_ALL],
    PERMISSION_ALL: [PERMISSION_ALL],
}

_MAX_HOLDERS_SHOWN = 3

# Who holds the record -> the roles of those people (a Role group holding it counts itself, even when it is empty) ->
# every role above. Custom objects are left out: whether their managers inherit is a setting the API does not expose.
_VIA_MANAGER_QUERY = """
MATCH (r:Resource)<-[hp:HAS_PERMISSION]-(holder)
WHERE r.external_id IN $resource_external_ids
  AND NOT r.kind ENDS WITH '__c'
  AND (holder:AppIdentity OR holder:Group)
  AND hp.access_type = $access_type
  AND hp.permission IN $levels
WITH DISTINCT r, holder, hp.permission AS permission
MATCH (holder)<-[:MEMBER_OF*0..6]-(member)-[:MEMBER_OF*0..1]->(role:Group)<-[:MANAGER_OF]-(:Group)
WITH DISTINCT r, holder, permission, role
MATCH (role)<-[:MANAGER_OF*1..30]-(manager_role:Group)
RETURN DISTINCT
  r.external_id AS resource_id,
  r.name AS resource_name,
  permission,
  CASE WHEN holder:Group THEN holder.name ELSE 'a user below it' END AS holder_name,
  holder.extra AS holder_extra,
  manager_role.external_id AS role_id,
  manager_role.name AS role_name,
  manager_role.attach_label AS attach_label
ORDER BY resource_name, role_name, holder_name
"""


def _managers_inherit(holder_extra: Any) -> bool:
    """False for a public group or queue with Grant Access Using Hierarchies turned off."""
    extra = json.loads(holder_extra) if isinstance(holder_extra, str) and holder_extra else {}
    return extra.get("managers_inherit", True)


def parse_via_manager_rows(rows: list[dict[str, Any]]) -> list[GrantWay]:
    """One way per record, level and manager role, naming whose access the role inherits."""
    holders_by_way: dict[tuple[str, str, str], list[str]] = {}
    row_by_way: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        if not _managers_inherit(row["holder_extra"]):
            continue
        key = (row["resource_id"], row["permission"], row["role_id"])
        row_by_way.setdefault(key, row)
        holders = holders_by_way.setdefault(key, [])
        if row["holder_name"] not in holders:
            holders.append(row["holder_name"])

    ways: list[GrantWay] = []
    for key, row in row_by_way.items():
        holders = holders_by_way[key]
        hidden = len(holders) - _MAX_HOLDERS_SHOWN
        shown = ", ".join(holders[:_MAX_HOLDERS_SHOWN]) + (f" and {hidden} more" if hidden > 0 else "")
        ways.append(
            GrantWay(
                target_kind="resource",
                target_name=row["resource_name"] or row["resource_id"],
                target_external_id=row["resource_id"],
                permission=row["permission"],
                extra_note=ACCESS_RECORD,
                access_type=ACCESS_RECORD,
                attach=row["attach_label"],
                subject_name=row["role_name"],
                subject_external_id=row["role_id"],
                via=f"via manager: this role is above people who have the record, through {shown}",
            )
        )
    return ways


async def fetch_via_manager_ways(
    *, tenant_id: str, scope_external_id: str, resource_external_ids: list[str], permission: str
) -> list[GrantWay]:
    """Roles above anyone who has the record: in Salesforce, managers get the record access of the people below them."""
    levels = _LEVELS_GIVING.get(permission, [])
    if not resource_external_ids or not levels:
        return []
    rows = await read_graph(
        tenant_id,
        _VIA_MANAGER_QUERY,
        {"resource_external_ids": resource_external_ids, "levels": levels, "access_type": ACCESS_RECORD},
    )
    ways = parse_via_manager_rows(rows)
    logger.info("fetch_via_manager_ways: resources=%s rows=%s ways=%s", resource_external_ids, len(rows), len(ways))
    return ways
