"""Salesforce role hierarchy ingestion → MANAGER_OF edges and role group membership.

Salesforce keeps no GroupMember rows for role groups: it derives them from User.UserRoleId and the role tree.
The graph mirrors that tree instead of flattening it:
user -> its Role group -> that role's RoleAndSubordinates group -> the parent role's RoleAndSubordinates group.
"""

from __future__ import annotations

import logging
from typing import Any

from simple_salesforce import Salesforce

from integrations.core.graph_writer import ConnectionRef, ManagerOfRow, MemberOfRow, merge_manager_of, merge_member_of
from integrations.salesforce.client import query_all
from integrations.salesforce.ingestion.groups import ROLE_AND_SUBORDINATES_GROUP_TYPES, ROLE_GROUP_TYPE
from integrations.salesforce.ingestion.shared import SALESFORCE_APP

logger = logging.getLogger(__name__)

_ROLE_SOQL = "SELECT Id, Name, ParentRoleId FROM UserRole"
_USER_SOQL = "SELECT Id, UserRoleId FROM User WHERE IsActive = true AND UserRoleId != null"
_ROLE_GROUP_SOQL = """
SELECT Id, Type, RelatedId
FROM Group
WHERE Type IN ('Role', 'RoleAndSubordinatesInternal')
"""


def _ancestor_role_ids(role_id: str, parent_by_role: dict[str, str | None]) -> set[str]:
    ancestors: set[str] = set()
    current: str | None = parent_by_role.get(role_id)
    while current:
        ancestors.add(current)
        current = parent_by_role.get(current)
    return ancestors


def build_manager_of_rows_from_role_tree(
    users: list[dict[str, Any]],
    roles: list[dict[str, Any]],
) -> list[ManagerOfRow]:
    """Build MANAGER_OF edges: users in strict ancestor roles manage users in descendant roles."""
    parent_by_role: dict[str, str | None] = {
        str(role["Id"]): str(role["ParentRoleId"]) if role.get("ParentRoleId") else None for role in roles
    }
    users_by_role: dict[str, list[str]] = {}
    for user in users:
        role_id = user.get("UserRoleId")
        if not role_id:
            continue
        users_by_role.setdefault(str(role_id), []).append(str(user["Id"]))

    descendant_roles_by_ancestor: dict[str, set[str]] = {}
    for role_id in users_by_role:
        for ancestor_id in _ancestor_role_ids(role_id, parent_by_role):
            descendant_roles_by_ancestor.setdefault(ancestor_id, set()).add(role_id)
        descendant_roles_by_ancestor.setdefault(role_id, set()).add(role_id)

    rows: list[ManagerOfRow] = []
    for ancestor_role_id, descendant_role_ids in descendant_roles_by_ancestor.items():
        manager_ids = users_by_role.get(ancestor_role_id, [])
        if not manager_ids:
            continue
        report_ids: list[str] = []
        for descendant_role_id in descendant_role_ids:
            if descendant_role_id == ancestor_role_id:
                continue
            report_ids.extend(users_by_role.get(descendant_role_id, []))
        for manager_id in manager_ids:
            for report_id in report_ids:
                if manager_id == report_id:
                    continue
                rows.append(
                    ManagerOfRow(
                        manager_app=SALESFORCE_APP,
                        manager_external_id=manager_id,
                        report_app=SALESFORCE_APP,
                        report_external_id=report_id,
                    )
                )
    deduped: dict[tuple[str, str, str, str], ManagerOfRow] = {}
    for row in rows:
        key = (
            row["manager_app"],
            row["manager_external_id"],
            row["report_app"],
            row["report_external_id"],
        )
        deduped[key] = row
    return list(deduped.values())


def build_role_group_member_rows(
    users: list[dict[str, Any]],
    roles: list[dict[str, Any]],
    role_groups: list[dict[str, Any]],
) -> list[MemberOfRow]:
    """User -> own Role group, Role group -> own RoleAndSubordinates group, and each RoleAndSubordinates
    group -> its parent role's RoleAndSubordinates group."""
    role_group_by_role: dict[str, str] = {}
    subtree_group_by_role: dict[str, str] = {}
    for group in role_groups:
        role_id = group.get("RelatedId")
        if not role_id:
            continue
        if group.get("Type") == ROLE_GROUP_TYPE:
            role_group_by_role[str(role_id)] = str(group["Id"])
        elif group.get("Type") in ROLE_AND_SUBORDINATES_GROUP_TYPES:
            subtree_group_by_role[str(role_id)] = str(group["Id"])

    rows: list[MemberOfRow] = []
    for user in users:
        group_id = role_group_by_role.get(str(user.get("UserRoleId") or ""))
        if group_id:
            rows.append(
                MemberOfRow(
                    member_kind="identity",
                    member_external_id=str(user["Id"]),
                    member_app=SALESFORCE_APP,
                    container_kind="group",
                    container_app=SALESFORCE_APP,
                    container_external_id=group_id,
                )
            )
    for role in roles:
        role_id = str(role["Id"])
        subtree_group_id = subtree_group_by_role.get(role_id)
        if subtree_group_id is None:
            continue
        role_group_id = role_group_by_role.get(role_id)
        if role_group_id:
            rows.append(
                MemberOfRow(
                    member_kind="group",
                    member_external_id=role_group_id,
                    member_app=SALESFORCE_APP,
                    container_kind="group",
                    container_app=SALESFORCE_APP,
                    container_external_id=subtree_group_id,
                )
            )
        parent_subtree_group_id = subtree_group_by_role.get(str(role.get("ParentRoleId") or ""))
        if parent_subtree_group_id:
            rows.append(
                MemberOfRow(
                    member_kind="group",
                    member_external_id=subtree_group_id,
                    member_app=SALESFORCE_APP,
                    container_kind="group",
                    container_app=SALESFORCE_APP,
                    container_external_id=parent_subtree_group_id,
                )
            )
    return rows


def fetch_manager_of_rows(sf: Salesforce) -> list[ManagerOfRow]:
    """Manager -> report pairs from the role tree (every user in a higher role manages those below)."""
    return build_manager_of_rows_from_role_tree(query_all(sf, _USER_SOQL), query_all(sf, _ROLE_SOQL))


async def ingest_roles(
    sf: Salesforce,
    *,
    connection: ConnectionRef,  # noqa: ARG001
) -> None:
    users = query_all(sf, _USER_SOQL)
    roles = query_all(sf, _ROLE_SOQL)
    rows = build_manager_of_rows_from_role_tree(users, roles)
    await merge_manager_of(rows)
    member_rows = build_role_group_member_rows(users, roles, query_all(sf, _ROLE_GROUP_SOQL))
    await merge_member_of(member_rows)
    logger.info("merged_manager_of count=%s role_group_member_of=%s", len(rows), len(member_rows))
