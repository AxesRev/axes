"""Salesforce profile assignment ingestion → ASSIGNED_PROFILE edges."""

from __future__ import annotations

import logging
from typing import Any

from simple_salesforce import Salesforce

from integrations.core.graph_writer import AssignedProfileRow, ConnectionRef, merge_assigned_profile
from integrations.salesforce.client import query_all
from integrations.salesforce.ids import graph_subject_from_user_or_group_id
from integrations.salesforce.ingestion.shared import SALESFORCE_APP

logger = logging.getLogger(__name__)

# Assigning a permission set group stores its hidden combined set in PermissionSetId and the group in
# PermissionSetGroupId; the graph links the user to the group's 0PG node.
_ASSIGNMENT_SOQL = (
    "SELECT Id, AssigneeId, PermissionSetId, PermissionSetGroupId, ExpirationDate FROM PermissionSetAssignment"
)
_USER_PROFILE_SOQL = "SELECT Id, ProfileId FROM User WHERE IsActive = true AND ProfileId != null"


def build_assignment_rows(
    assignments: list[dict[str, Any]],
    users: list[dict[str, Any]],
) -> list[AssignedProfileRow]:
    rows: list[AssignedProfileRow] = []
    for assignment in assignments:
        assignee_id = str(assignment["AssigneeId"])
        profile_id = str(assignment.get("PermissionSetGroupId") or assignment["PermissionSetId"])
        subject = graph_subject_from_user_or_group_id(assignee_id)
        if subject is None:
            continue
        rows.append(
            AssignedProfileRow(
                subject_kind=subject.kind,
                subject_external_id=subject.external_id,
                subject_app=SALESFORCE_APP,
                profile_app=SALESFORCE_APP,
                profile_external_id=profile_id,
                expiration_date=str(assignment["ExpirationDate"]) if assignment.get("ExpirationDate") else None,
            )
        )
    for user in users:
        rows.append(
            AssignedProfileRow(
                subject_kind="identity",
                subject_external_id=str(user["Id"]),
                subject_app=SALESFORCE_APP,
                profile_app=SALESFORCE_APP,
                profile_external_id=str(user["ProfileId"]),
                expiration_date=None,
            )
        )
    return rows


async def ingest_assignments(
    sf: Salesforce,
    *,
    connection: ConnectionRef,  # noqa: ARG001
) -> None:
    assignments = query_all(sf, _ASSIGNMENT_SOQL)
    users = query_all(sf, _USER_PROFILE_SOQL)
    rows = build_assignment_rows(assignments, users)
    await merge_assigned_profile(rows)
    logger.info("merged_assigned_profile count=%s", len(rows))
