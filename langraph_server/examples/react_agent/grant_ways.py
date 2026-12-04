"""Existing graph grant paths for the detected scope or instance."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from examples.react_agent.graph_db import read_graph

logger = logging.getLogger(__name__)

_GRANT_WAYS_QUERY = """
MATCH (rt:Scope {external_id: $scope_external_id})
OPTIONAL MATCH (r:Resource)
WHERE r.external_id IN $resource_external_ids
WITH rt, collect(r) AS resources
WITH [rt] + resources AS targets
UNWIND targets AS target
MATCH (subject)-[hp:HAS_PERMISSION]->(target)
WHERE (subject:Profile OR subject:Group OR subject:AppConnection)
  AND coalesce(hp.effect, 'grant') <> 'mute'
  AND (size($permissions) = 0 OR hp.permission IN $permissions)
OPTIONAL MATCH (assigned_group:Group)-[:ASSIGNED_PROFILE]->(subject)
WHERE subject:Profile
WITH target, hp, subject,
     [g IN collect(DISTINCT assigned_group) WHERE g IS NOT NULL | {
         name: g.name,
         external_id: g.external_id
     }] AS assigned_groups
RETURN
  CASE WHEN target:Scope THEN 'scope' ELSE 'resource' END AS target_kind,
  target.name AS target_name,
  target.external_id AS target_external_id,
  hp.permission AS permission,
  hp.extra AS extra,
  CASE WHEN subject:Profile THEN 'profile' WHEN subject:AppConnection THEN 'connection' ELSE 'group' END
    AS subject_kind,
  subject.name AS subject_name,
  subject.external_id AS subject_external_id,
  subject.extra AS subject_extra,
  assigned_groups
ORDER BY target_kind, target.name, permission, subject_kind, subject.name
"""


@dataclass(frozen=True, slots=True)
class GrantWay:
    target_kind: str
    target_name: str
    target_external_id: str
    permission: str
    extra_note: str
    attach: str
    subject_name: str
    subject_external_id: str
    via: str
    access_type: str = ""
    """Level of the grant from the edge's extra: object, field, record, system ('' when the app has none)."""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _extra_note(extra: Any) -> str:
    payload = extra
    if isinstance(extra, str) and extra.strip():
        try:
            payload = json.loads(extra)
        except json.JSONDecodeError:
            return extra.strip()
    if not isinstance(payload, dict):
        return ""
    access_type = _text(payload.get("access_type"))
    fields = payload.get("fields")
    if access_type == "field" and isinstance(fields, list) and fields:
        names = ", ".join(_text(field) for field in fields if _text(field))
        return f"field ({names})" if names else "field"
    return access_type


def _access_type(extra: Any) -> str:
    payload = extra
    if isinstance(extra, str) and extra.strip():
        try:
            payload = json.loads(extra)
        except json.JSONDecodeError:
            return ""
    return _text(payload.get("access_type")) if isinstance(payload, dict) else ""


EVERYONE_ATTACH = "everyone in the app already has it:"
"""A way held by the app connection: every user of the app holds it, the requester included."""

_PROFILE_ATTACH_BY_KIND = {
    "profile": "assign profile",
    "permission_set": "assign permission set",
    "permission_set_group": "assign permission set group",
}


def _profile_attach(extra: Any) -> str:
    """Profile nodes are profiles, permission sets or permission set groups; each is assigned differently."""
    payload = extra
    if isinstance(extra, str) and extra.strip():
        try:
            payload = json.loads(extra)
        except json.JSONDecodeError:
            return "assign profile"
    if not isinstance(payload, dict):
        return "assign profile"
    attach = _PROFILE_ATTACH_BY_KIND.get(_text(payload.get("kind")), "assign profile")
    if payload.get("session_activation_required"):
        attach += " (applies only in a session where it is activated)"
    return attach


def _group_attach(extra: Any) -> str:
    """How a user gets into a group: role groups follow the user's role, so joining one means a role change."""
    payload = extra
    if isinstance(extra, str) and extra.strip():
        try:
            payload = json.loads(extra)
        except json.JSONDecodeError:
            return "add to group"
    kind = _text(payload.get("kind")) if isinstance(payload, dict) else ""
    if kind == "role":
        return "change the user's role to"
    if kind == "role_and_subordinates":
        return "change the user's role to this role or one below it:"
    return "add to group"


def _map_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def parse_grant_way_rows(rows: list[dict[str, Any]]) -> list[GrantWay]:
    ways: list[GrantWay] = []
    seen: set[tuple[str, str, str, str, str, str]] = set()

    def add(way: GrantWay) -> None:
        # access_type is part of the key: one profile can hold the same permission at object and field level.
        key = (way.target_external_id, way.permission, way.access_type, way.attach, way.subject_external_id, way.via)
        if not way.subject_name or not way.subject_external_id or key in seen:
            return
        seen.add(key)
        ways.append(way)

    for row in rows:
        target_kind = _text(row.get("target_kind"))
        target_name = _text(row.get("target_name"))
        target_external_id = _text(row.get("target_external_id"))
        permission = _text(row.get("permission"))
        extra_note = _extra_note(row.get("extra"))
        access_type = _access_type(row.get("extra"))
        subject_kind = _text(row.get("subject_kind"))
        subject_name = _text(row.get("subject_name"))
        subject_external_id = _text(row.get("subject_external_id"))
        if not target_kind or not permission or not subject_kind:
            continue
        if subject_kind == "profile":
            attach = _profile_attach(row.get("subject_extra"))
        elif subject_kind == "connection":
            attach = EVERYONE_ATTACH
        else:
            attach = _group_attach(row.get("subject_extra"))
        add(
            GrantWay(
                target_kind=target_kind,
                target_name=target_name or target_external_id,
                target_external_id=target_external_id,
                permission=permission,
                extra_note=extra_note,
                access_type=access_type,
                attach=attach,
                subject_name=subject_name,
                subject_external_id=subject_external_id,
                via="",
            )
        )
        if subject_kind != "profile":
            continue
        # A bundle that contains this profile (Salesforce permission set group) is not added from here: the
        # bundle holds its own HAS_PERMISSION edges, computed with muting, so it is found as a subject itself.
        for group in _map_list(row.get("assigned_groups")):
            group_name = _text(group.get("name"))
            group_id = _text(group.get("external_id"))
            add(
                GrantWay(
                    target_kind=target_kind,
                    target_name=target_name or target_external_id,
                    target_external_id=target_external_id,
                    permission=permission,
                    extra_note=extra_note,
                    access_type=access_type,
                    attach="add to group",
                    subject_name=group_name,
                    subject_external_id=group_id,
                    via=f"already assigned {subject_name} ({subject_external_id})",
                )
            )
    return ways


RECORD_ACCESS_REQUIRES_SCOPE_ACCESS: frozenset[str] = frozenset({"salesforce"})
"""Apps where access to one record needs access to its scope too (Salesforce: object permission + record share)."""


@dataclass(frozen=True, slots=True)
class GrantRequirement:
    """One part of the requested access. Every requirement must be met for the access to work."""

    target_kind: str
    target_name: str
    target_external_ids: list[str]
    permission: str
    level: str
    ways: list[GrantWay]

    def as_state(self) -> dict[str, Any]:
        return {
            "target_kind": self.target_kind,
            "target_name": self.target_name,
            "target_external_ids": self.target_external_ids,
            "permission": self.permission,
            "level": self.level,
            "subject_ids": sorted({way.subject_external_id for way in self.ways}),
            "ways": [
                {
                    "permission": way.permission,
                    "extra_note": way.extra_note,
                    "attach": way.attach,
                    "subject_name": way.subject_name,
                    "subject_external_id": way.subject_external_id,
                    "via": way.via,
                }
                for way in self.ways
            ],
        }


def build_grant_requirements(
    ways: list[GrantWay],
    *,
    app: str,
    scope_external_id: str,
    scope_name: str,
    resources: list[tuple[str, str]],
    permission: str,
) -> list[GrantRequirement]:
    """Split grant ways into the requirements the access needs, grouped by target and access level.

    On the scope, whole-object ways (object or system level) and field-level ways are separate requirements:
    field access does not replace object access, and both are needed (Salesforce: edit on the Account object
    AND edit on Account fields). A record request in an app where record access also needs scope access
    (RECORD_ACCESS_REQUIRES_SCOPE_ACCESS) adds one record-level requirement per record; elsewhere a way on the
    record or on its scope is enough, so they form one requirement.
    """

    def ways_for(target_ids: list[str]) -> list[GrantWay]:
        # related_records: a record's level on its child records (AccountShare.ContactAccessLevel), not on the record
        return [way for way in ways if way.target_external_id in target_ids and way.access_type != "related_records"]

    # A way on the scope that covers every record of it (org-wide default) is record access, not object access.
    all_records = [way for way in ways_for([scope_external_id]) if way.access_type == "all_records"]

    def scope_requirements() -> list[GrantRequirement]:
        scope_ways = [way for way in ways_for([scope_external_id]) if way.access_type != "all_records"]
        whole = [way for way in scope_ways if way.access_type != "field"]
        fields = [way for way in scope_ways if way.access_type == "field"]
        level = next((way.access_type for way in whole if way.access_type), "object")
        requirements = [GrantRequirement("scope", scope_name, [scope_external_id], permission, level, whole)]
        if fields:
            requirements.append(
                GrantRequirement("scope", f"{scope_name} fields", [scope_external_id], permission, "field", fields)
            )
        return requirements

    if not resources:
        return scope_requirements()
    if app not in RECORD_ACCESS_REQUIRES_SCOPE_ACCESS:
        targets = [rid for rid, _ in resources] + [scope_external_id]
        name = ", ".join(rname for _, rname in resources)
        return [GrantRequirement("resource", name, targets, permission, "record", ways_for(targets))]
    requirements = scope_requirements()
    for rid, rname in resources:
        requirements.append(
            GrantRequirement("resource", rname, [rid], permission, "record", ways_for([rid]) + all_records)
        )
    return requirements


def held_subject_ids(user_contexts: list[Any]) -> set[str]:
    """Profiles and groups the requester holds (groups include nested-group inheritance)."""
    return {item.external_id for ctx in user_contexts for item in [*ctx.groups, *ctx.profiles]}


def _requirement_label(req: dict[str, Any]) -> str:
    level = req.get("level") or ("scope" if req["target_kind"] == "scope" else "record")
    ids = ", ".join(req["target_external_ids"])
    return f"{req['permission']} on {req['target_kind']} {req['target_name']} ({ids}), {level} level"


def _format_way(way: dict[str, Any], held: set[str]) -> str:
    perm = f"{way['permission']} ({way['extra_note']})" if way.get("extra_note") else way["permission"]
    via = f" [{way['via']}]" if way.get("via") else ""
    holds = way["subject_external_id"] in held or way["attach"] == EVERYONE_ATTACH
    already = " [REQUESTER ALREADY HOLDS THIS]" if holds else ""
    return f'    - {way["attach"]} "{way["subject_name"]}" ({way["subject_external_id"]}), {perm}{via}{already}'


def format_requested_access(requirements: list[dict[str, Any]]) -> str:
    """The requested access for task prompts: every requirement, judged and granted as one unit."""
    if not requirements:
        return "requested access: (none detected)\n"
    lines = [f"  {i}. {_requirement_label(req)}" for i, req in enumerate(requirements, start=1)]
    if len(requirements) == 1:
        return "requested access:\n" + "\n".join(lines) + "\n"
    return (
        f"requested access, {len(requirements)} parts that form ONE unit (every part is needed for the access to work):\n"
        + "\n".join(lines)
        + "\nJudge and grant them together: all of them or none. Never approve or apply one part alone.\n"
    )


def format_grant_requirements(requirements: list[dict[str, Any]], held: set[str] | None = None) -> str:
    """The grant-ways catalog grouped by requirement, for the system prompt."""
    held = held or set()
    if not requirements:
        return ""
    lines = ["Existing ways to add the requested access (existing HAS_PERMISSION holders):"]
    if len(requirements) > 1:
        lines.append(
            f"This access has {len(requirements)} requirements. They form ONE unit: the access only works when every "
            "requirement is met. Pick one way for each requirement and apply all of them. If a requirement is already "
            "met, leave it as is. If any requirement has no acceptable way, the access as a whole cannot be granted."
        )
    lines.append("Pick the most fitting existing way over creating new grant edges.")
    for index, req in enumerate(requirements, start=1):
        ways = req.get("ways") or []
        met = any(way["subject_external_id"] in held or way["attach"] == EVERYONE_ATTACH for way in ways)
        status = " [ALREADY MET: the requester holds one of these ways]" if met else ""
        prefix = f"Requirement {index} of {len(requirements)}: " if len(requirements) > 1 else "Requirement: "
        lines.append(f"{prefix}{_requirement_label(req)}{status}")
        if not ways:
            lines.append("    (no existing way: no profile or group holds this permission on this target)")
        lines += [_format_way(way, held) for way in ways]
    return "\n".join(lines) + "\n\n"


async def fetch_grant_ways(
    *,
    tenant_id: str,
    scope_external_id: str,
    resource_external_ids: list[str],
    permissions: list[str] | None = None,
) -> list[GrantWay]:
    type_id = scope_external_id.strip()
    if not type_id:
        return []

    rows = await read_graph(
        tenant_id,
        _GRANT_WAYS_QUERY,
        {
            "scope_external_id": type_id,
            "resource_external_ids": resource_external_ids,
            "permissions": [name for name in (permissions or []) if name.strip()],
        },
    )
    ways = parse_grant_way_rows(rows)
    logger.info(
        "fetch_grant_ways: type=%s resources=%s rows=%s ways=%s",
        type_id,
        resource_external_ids,
        len(rows),
        len(ways),
    )
    return ways
