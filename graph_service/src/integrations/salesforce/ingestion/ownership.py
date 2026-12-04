"""Ingest record ownership as AppIdentity/Group -[:HAS_PERMISSION {permission: owner}]-> Resource.

Objects with a Share table already list the owner as an Owner row (see record_access). Custom objects without
one (public read/write sharing) have no such row, so their owners are read from the records' OwnerId.
"""

from __future__ import annotations

from typing import Any

from common.permissions import PERMISSION_ALL, PERMISSION_EFFECT_GRANT

from integrations.core.graph_writer import ConnectionRef, PermissionRow, ResourceRow
from integrations.salesforce.ids import graph_subject_from_user_or_group_id
from integrations.salesforce.ingestion.resources import resource_row_from_record
from integrations.salesforce.ingestion.shared import SALESFORCE_APP
from integrations.salesforce.models import build_owner_permission_extra


def resource_row_from_owned_record(
    record: dict[str, Any],
    *,
    sobject_type: str,
    connection: ConnectionRef,
) -> ResourceRow:
    record_id = str(record["Id"])
    name = str(record.get("Name") or record_id)
    return resource_row_from_record(
        record_id,
        sobject_type=sobject_type,
        connection=connection,
        name=name,
    )


def owner_permission_edge_from_record(record: dict[str, Any]) -> PermissionRow | None:
    owner_id = record.get("OwnerId")
    record_id = record.get("Id")
    if not owner_id or not record_id:
        return None
    subject = graph_subject_from_user_or_group_id(str(owner_id))
    if subject is None:
        return None
    record_id_str = str(record_id)
    return PermissionRow(
        subject_kind=subject.kind,
        subject_external_id=subject.external_id,
        subject_app=SALESFORCE_APP,
        target_kind="resource",
        target_external_id=record_id_str,
        permission=PERMISSION_ALL,  # same level as an Owner row in a Share table
        effect=PERMISSION_EFFECT_GRANT,
        extra=build_owner_permission_extra(record_id=record_id_str),
    )
