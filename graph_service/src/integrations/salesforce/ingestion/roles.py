"""Salesforce role hierarchy ingestion → MANAGER_OF edges between roles and role group membership.

Salesforce keeps no GroupMember rows for role groups: it derives them from User.UserRoleId and the role tree.
The graph mirrors that tree instead of flattening it:
user -> its Role group -> that role's RoleAndSubordinates group -> the parent role's RoleAndSubordinates group.
"""

from __future__ import annotations

import logging
from typing import Any

from simple_salesforce import Salesforce

from integrations.core.graph_writer import ManagerOfRow, MemberOfRow
from integrations.salesforce.client import query_all
from integrations.salesforce.ingestion.groups import ROLE_AND_SUBORDINATES_GROUP_TYPES, ROLE_GROUP_TYPE

logger = logging.getLogger(__name__)

_ROLE_SOQL = "SELECT Id, Name, ParentRoleId FROM UserRole"
_USER_SOQL = "SELECT Id, UserRoleId FROM User WHERE IsActive = true AND UserRoleId != null"
_ROLE_GROUP_SOQL = """
SELECT Id, Type, RelatedId
FROM Group
WHERE Type IN ('Role', 'RoleAndSubordinatesInternal')
"""


def build_manager_of_rows(roles: list[dict[str, Any]], role_groups: list[dict[str, Any]]) -> list[ManagerOfRow]:
    """Each role's Role group -> the Role groups of the roles right below it. Roles nobody is in keep their place, so
    the chain never breaks."""
    group_by_role = {
        str(group["RelatedId"]): str(group["Id"])
        for group in role_groups
        if group.get("Type") == ROLE_GROUP_TYPE and group.get("RelatedId")
    }
    rows: list[ManagerOfRow] = []
    for role in roles:
        manager_group = group_by_role.get(str(role.get("ParentRoleId") or ""))
        report_group = group_by_role.get(str(role["Id"]))
        if manager_group and report_group:
            rows.append(ManagerOfRow(manager_group_external_id=manager_group, report_group_external_id=report_group))
    return rows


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
                    container_kind="group",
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
                    container_kind="group",
                    container_external_id=subtree_group_id,
                )
            )
        parent_subtree_group_id = subtree_group_by_role.get(str(role.get("ParentRoleId") or ""))
        if parent_subtree_group_id:
            rows.append(
                MemberOfRow(
                    member_kind="group",
                    member_external_id=subtree_group_id,
                    container_kind="group",
                    container_external_id=parent_subtree_group_id,
                )
            )
    return rows


def fetch_manager_of_rows(sf: Salesforce) -> list[ManagerOfRow]:
    return build_manager_of_rows(query_all(sf, _ROLE_SOQL), query_all(sf, _ROLE_GROUP_SOQL))


def fetch_role_group_member_rows(sf: Salesforce) -> list[MemberOfRow]:
    """Role group membership, derived from each user's role and the role tree."""
    return build_role_group_member_rows(
        query_all(sf, _USER_SOQL), query_all(sf, _ROLE_SOQL), query_all(sf, _ROLE_GROUP_SOQL)
    )
