"""Salesforce master-detail sharing → Scope -[:INHERITS_ACCESS_FROM]-> Scope edges.

An object whose org-wide default is ControlledByParent has no Share table and no owner: a user can see or edit
a record when they can see or edit its parent record (through the master-detail field). The graph links the
child object's Scope to the parent object's Scope; records are not linked one by one.
"""

from __future__ import annotations

import logging
from typing import Any

from simple_salesforce import Salesforce

from integrations.core.graph_writer import InheritsAccessRow

logger = logging.getLogger(__name__)

CONTROLLED_BY_PARENT = "ControlledByParent"


def master_detail_parents(describe_fields: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(field name, parent SObject) for master-detail fields (they carry a relationshipOrder; lookups do not)."""
    parents: list[tuple[str, str]] = []
    for field in describe_fields:
        if field.get("type") != "reference" or field.get("relationshipOrder") is None:
            continue
        for parent in field.get("referenceTo") or []:
            parents.append((str(field["name"]), str(parent)))
    return parents


def _describe_fields(sf: Salesforce, sobject: str) -> list[dict[str, Any]]:
    try:
        payload = getattr(sf, sobject).describe()
    except Exception as exc:  # noqa: BLE001 - one failing describe must not stop ingestion
        logger.debug("master_detail_describe_failed sobject=%s error=%s", sobject, exc)
        return []
    return list(payload.get("fields", [])) if isinstance(payload, dict) else []


def fetch_inherits_access_rows(
    sf: Salesforce,
    *,
    sharing_models: dict[str, str],
    scopes_by_name: dict[str, str],
) -> list[InheritsAccessRow]:
    """Controlled-by-parent objects inherit access from their master-detail parents."""
    rows: list[InheritsAccessRow] = []
    without_master_detail: list[str] = []
    for sobject, sharing_model in sorted(sharing_models.items()):
        if sharing_model != CONTROLLED_BY_PARENT or sobject not in scopes_by_name:
            continue
        parents = master_detail_parents(_describe_fields(sf, sobject))
        if not parents:
            without_master_detail.append(sobject)
        for field_name, parent in parents:
            if parent in scopes_by_name:
                rows.append(
                    InheritsAccessRow(
                        child_scope_external_id=scopes_by_name[sobject],
                        parent_scope_external_id=scopes_by_name[parent],
                        field=field_name,
                    )
                )
    logger.info(
        "inherits_access edges=%s controlled_by_parent_without_master_detail=%s",
        len(rows),
        len(without_master_detail),
    )
    return rows
