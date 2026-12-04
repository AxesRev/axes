"""Salesforce group ingestion → Group nodes and MEMBER_OF edges."""

from __future__ import annotations

import logging
from typing import Any

from simple_salesforce import Salesforce

from integrations.core.graph_writer import ConnectionRef, GroupRow, MemberOfRow
from integrations.salesforce.client import query_all
from integrations.salesforce.ids import graph_subject_from_user_or_group_id
from integrations.salesforce.ingestion.shared import SALESFORCE_APP
from integrations.salesforce.models import SalesforceGroupExtra
from integrations.salesforce.soql import build_group_by_ids_soql

logger = logging.getLogger(__name__)

_GROUP_SOQL = """
SELECT Id, Name, DeveloperName, Type, RelatedId
FROM Group
WHERE Type IN ('Regular', 'Queue', 'Role', 'RoleAndSubordinatesInternal')
"""

# All Internal Users (Type Organization) is the whole org, so the graph uses the AppConnection for it, not a group.
_ORGANIZATION_GROUP_SOQL = "SELECT Id FROM Group WHERE Type = 'Organization'"

_GROUP_MEMBER_SOQL = """
SELECT Id, GroupId, UserOrGroupId
FROM GroupMember
"""


ROLE_GROUP_TYPE = "Role"
ROLE_AND_SUBORDINATES_GROUP_TYPES = frozenset({"RoleAndSubordinates", "RoleAndSubordinatesInternal"})


def _group_kind(group_type: str) -> str:
    if group_type == "Regular":
        return "public_group"
    if group_type == "Queue":
        return "queue"
    if group_type == ROLE_GROUP_TYPE:
        return "role"
    if group_type in ROLE_AND_SUBORDINATES_GROUP_TYPES:
        return "role_and_subordinates"
    return "other"


# Role groups follow the user's role, so joining one means a role change.
_ATTACH_LABEL_BY_KIND = {
    "role": "change the user's role to",
    "role_and_subordinates": "change the user's role to this role or one below it:",
}


def group_row_from_record(group: dict[str, Any], *, connection: ConnectionRef) -> GroupRow:
    group_type = str(group.get("Type") or "Regular")
    kind = _group_kind(group_type)
    is_role_group = kind in {"role", "role_and_subordinates"}
    role_id = str(group["RelatedId"]) if is_role_group and group.get("RelatedId") else None
    extra = SalesforceGroupExtra(kind=kind, role_id=role_id)  # type: ignore[arg-type]
    return GroupRow(
        external_id=str(group["Id"]),
        name=str(group.get("DeveloperName") or group.get("Name") or group["Id"]),
        description=str(group.get("Name") or ""),
        attach_label=_ATTACH_LABEL_BY_KIND.get(kind, "add to group"),
        extra=extra.model_dump(),
        connection_app=connection["app"],
        connection_external_id=connection["external_id"],
    )


def build_group_member_rows(
    members: list[dict[str, Any]],
    *,
    known_user_ids: set[str],
    known_group_ids: set[str],
) -> list[MemberOfRow]:
    rows: list[MemberOfRow] = []
    for member in members:
        group_id = str(member["GroupId"])
        member_id = str(member["UserOrGroupId"])
        subject = graph_subject_from_user_or_group_id(member_id)
        if subject is None:
            continue
        if subject.kind == "identity" and subject.external_id not in known_user_ids:
            continue
        if subject.kind == "group" and subject.external_id not in known_group_ids:
            continue
        rows.append(
            MemberOfRow(
                member_kind=subject.kind,
                member_external_id=subject.external_id,
                member_app=SALESFORCE_APP,
                container_kind="group",
                container_app=SALESFORCE_APP,
                container_external_id=group_id,
            )
        )
    return rows


def fetch_organization_group_ids(sf: Salesforce) -> set[str]:
    """Id of All Internal Users: a share to it is a share to the whole org (the AppConnection)."""
    return {str(row["Id"]) for row in query_all(sf, _ORGANIZATION_GROUP_SOQL)}


def fetch_group_rows(sf: Salesforce, *, connection: ConnectionRef) -> list[GroupRow]:
    return [group_row_from_record(group, connection=connection) for group in query_all(sf, _GROUP_SOQL)]


def fetch_group_member_rows(
    sf: Salesforce, *, known_user_ids: set[str], known_group_ids: set[str]
) -> list[MemberOfRow]:
    """GroupMember rows: users and groups in public groups and queues."""
    return build_group_member_rows(
        query_all(sf, _GROUP_MEMBER_SOQL),
        known_user_ids=known_user_ids,
        known_group_ids=known_group_ids,
    )


def fetch_group_rows_for_ids(
    sf: Salesforce,
    *,
    connection: ConnectionRef,
    group_ids: set[str],
    known_group_ids: set[str],
) -> list[GroupRow]:
    """Groups referenced by grants but not ingested yet."""
    missing = sorted(group_ids - known_group_ids)
    if not missing:
        return []
    groups = query_all(sf, build_group_by_ids_soql(missing))
    logger.info("groups_for_ids added=%s", len(groups))
    return [group_row_from_record(group, connection=connection) for group in groups]
