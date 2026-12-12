"""Existing graph grant paths for the detected scope or instance."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import Any, Literal

from common.permissions import (
    ACCESS_ALL_RECORDS,
    ACCESS_FIELD,
    ACCESS_OBJECT,
    ACCESS_RELATED_RECORDS,
    EVERY_RECORD_PERMISSIONS,
    RECORD_ACCESS_REQUIRES_SCOPE_ACCESS,
    field_permission_for,
    object_permission_for,
    record_permissions_giving,
)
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
OPTIONAL MATCH (nested:Group)-[:MEMBER_OF*1..5]->(subject)
WHERE subject:Group
WITH target, hp, subject, assigned_groups,
     [g IN collect(DISTINCT nested) WHERE g IS NOT NULL | {
         name: g.name,
         external_id: g.external_id,
         attach_label: g.attach_label
     }] AS nested_groups
RETURN
  CASE WHEN target:Scope THEN 'scope' ELSE 'resource' END AS target_kind,
  target.name AS target_name,
  target.external_id AS target_external_id,
  hp.permission AS permission,
  hp.access_type AS access_type,
  hp.extra AS extra,
  CASE WHEN subject:Profile THEN 'profile' WHEN subject:AppConnection THEN 'connection' ELSE 'group' END
    AS subject_kind,
  subject.name AS subject_name,
  subject.external_id AS subject_external_id,
  subject.attach_label AS subject_attach_label,
  subject.activation_required AS activation_required,
  assigned_groups,
  nested_groups
ORDER BY target_kind, target.name, permission, subject_kind, subject.name
"""


Excess = Literal["", "level", "every_record"]
"""What the subject of a way gives beyond the request: nothing, a higher permission, or every record of the scope."""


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
    """What the grant covers (common.permissions.AccessType)."""
    fields: tuple[str, ...] = ()
    """The fields a field-level grant covers."""
    conditional: bool = False
    """Holding it may not give the access: it applies only in activated sessions, or depends on an unknown setting."""
    excess: Excess = ""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _granted_fields(access_type: str, extra: Any) -> tuple[str, ...]:
    """The field names of a field-level grant."""
    if access_type != ACCESS_FIELD:
        return ()
    try:
        payload = json.loads(extra) if isinstance(extra, str) else extra
    except json.JSONDecodeError:
        payload = None
    fields = payload.get("fields") if isinstance(payload, dict) else None
    return tuple(_text(field) for field in fields or [] if _text(field))


EVERYONE_ATTACH = "everyone in the app (except external users) has it:"
"""A way held by the app connection: every non-external user of the app holds it."""


def _attach(row: dict[str, Any]) -> str:
    """How the requester would get the subject, from the node's attach_label (written by each app's ingestion)."""
    if row.get("subject_kind") == "connection":
        return EVERYONE_ATTACH
    default = "assign profile" if row.get("subject_kind") == "profile" else "add to group"
    attach = _text(row.get("subject_attach_label")) or default
    if row.get("activation_required"):
        attach += " (applies only in a session where it is activated)"
    return attach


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
        access_type = _text(row.get("access_type"))
        fields = _granted_fields(access_type, row.get("extra"))
        extra_note = f"{access_type} ({', '.join(fields)})" if fields else access_type
        conditional = bool(row.get("activation_required"))
        subject_kind = _text(row.get("subject_kind"))
        subject_name = _text(row.get("subject_name"))
        subject_external_id = _text(row.get("subject_external_id"))
        if not target_kind or not permission or not subject_kind:
            continue
        attach = _attach(row)
        add(
            GrantWay(
                target_kind=target_kind,
                target_name=target_name or target_external_id,
                target_external_id=target_external_id,
                permission=permission,
                extra_note=extra_note,
                access_type=access_type,
                fields=fields,
                conditional=conditional,
                attach=attach,
                subject_name=subject_name,
                subject_external_id=subject_external_id,
                via="",
            )
        )
        for group in _map_list(row.get("nested_groups")):
            add(
                GrantWay(
                    target_kind=target_kind,
                    target_name=target_name or target_external_id,
                    target_external_id=target_external_id,
                    permission=permission,
                    extra_note=extra_note,
                    access_type=access_type,
                    attach=_text(group.get("attach_label")) or "add to group",
                    subject_name=_text(group.get("name")),
                    subject_external_id=_text(group.get("external_id")),
                    via=f"a member of {subject_name}, which has it",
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
                    fields=fields,
                    conditional=conditional,
                    attach="add to group",
                    subject_name=group_name,
                    subject_external_id=group_id,
                    via=f"already assigned {subject_name} ({subject_external_id})",
                )
            )
    return ways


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
                    "fields": list(way.fields),
                    "conditional": way.conditional,
                    "excess": way.excess,
                }
                for way in self.ways
            ],
        }


def _mark_excess(ways: list[GrantWay], *, app: str, wanted: str, also_given: list[GrantWay]) -> list[GrantWay]:
    """Mark the ways whose subject gives more than ``wanted``, judged by everything in ``also_given`` it holds: a role
    with both read and edit on a record is not a read-only way."""
    higher = set(record_permissions_giving(app, wanted)) - {wanted}
    given: dict[str, set[str]] = {}
    for way in also_given:
        given.setdefault(way.subject_external_id, set()).add(way.permission)

    def excess(way: GrantWay) -> Excess:
        extra = given.get(way.subject_external_id, set()) & higher
        if extra & EVERY_RECORD_PERMISSIONS:
            return "every_record"
        return "level" if extra else ""

    return [replace(way, excess=excess(way)) for way in ways]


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

    A way that gives more than was asked is kept, marked with its excess: it tells who already has the access, but
    is not offered like the others (see ``_offered_ways``).
    """
    record_permissions = record_permissions_giving(app, permission)

    def ways_for(target_ids: list[str]) -> list[GrantWay]:
        # related_records: a record's level on its child records (AccountShare.ContactAccessLevel), not on the record
        return [
            way for way in ways if way.target_external_id in target_ids and way.access_type != ACCESS_RELATED_RECORDS
        ]

    scope_ways = ways_for([scope_external_id])
    # A way on the scope that covers every record of it (org-wide default, view all) is record access too.
    all_records = [
        way
        for way in scope_ways
        if way.permission in record_permissions
        and (way.access_type == ACCESS_ALL_RECORDS or way.permission in EVERY_RECORD_PERMISSIONS)
    ]

    def record_ways(target_ids: list[str]) -> list[GrantWay]:
        on_record = [way for way in ways_for(target_ids) if way.permission in record_permissions]
        marked = _mark_excess(on_record, app=app, wanted=permission, also_given=on_record + all_records)
        if permission in EVERY_RECORD_PERMISSIONS:
            return marked + all_records
        return marked + [replace(way, excess="every_record") for way in all_records]

    def scope_requirements() -> list[GrantRequirement]:
        def ways_giving(wanted: str, pool: list[GrantWay]) -> list[GrantWay]:
            exact = [way for way in pool if way.permission == wanted]
            return _mark_excess(exact, app=app, wanted=wanted, also_given=pool)

        whole = ways_giving(
            object_permission_for(permission),
            [way for way in scope_ways if way.access_type not in (ACCESS_ALL_RECORDS, ACCESS_FIELD)],
        )
        fields = ways_giving(
            field_permission_for(permission), [way for way in scope_ways if way.access_type == ACCESS_FIELD]
        )
        level = next((way.access_type for way in whole if way.access_type), ACCESS_OBJECT)
        requirements = [GrantRequirement("scope", scope_name, [scope_external_id], permission, level, whole)]
        if fields:
            requirements.append(
                GrantRequirement("scope", f"{scope_name} fields", [scope_external_id], permission, "field", fields)
            )
        return requirements

    if app not in RECORD_ACCESS_REQUIRES_SCOPE_ACCESS:
        if not resources:
            return [
                GrantRequirement(
                    "scope",
                    scope_name,
                    [scope_external_id],
                    permission,
                    ACCESS_ALL_RECORDS,
                    _mark_excess(all_records, app=app, wanted=permission, also_given=all_records),
                )
            ]
        resource_ids = [rid for rid, _ in resources]
        name = ", ".join(rname for _, rname in resources)
        targets = [*resource_ids, scope_external_id]
        return [GrantRequirement("resource", name, targets, permission, "record", record_ways(resource_ids))]
    if not resources:
        return scope_requirements()
    requirements = scope_requirements()
    for rid, rname in resources:
        requirements.append(GrantRequirement("resource", rname, [rid], permission, "record", record_ways([rid])))
    return requirements


def held_subject_ids(user_contexts: list[Any]) -> set[str]:
    """Profiles, groups (with nested-group inheritance) and app connections whose org-wide grants reach the requester."""
    return {
        *(item.external_id for ctx in user_contexts for item in [*ctx.groups, *ctx.profiles]),
        *(group_id for ctx in user_contexts for group_id in ctx.inherited_group_ids),
        *(connection_id for ctx in user_contexts for connection_id in ctx.org_wide_connection_ids),
    }


def _held_ways(req: dict[str, Any], held: set[str]) -> list[dict[str, Any]]:
    """The ways that surely give the requester this part of the access."""
    return [way for way in req.get("ways") or [] if way["subject_external_id"] in held and not way["conditional"]]


def _is_met(req: dict[str, Any], held: set[str]) -> bool:
    ways = req.get("ways") or []
    held_ways = _held_ways(req, held)
    # Field ways differ in the fields they cover, and which field the request is about is not detected. So field access
    # counts only when the requester has every field that can be granted.
    grantable_fields = {field for way in ways for field in way["fields"]}
    held_fields = {field for way in held_ways for field in way["fields"]}
    return bool(held_ways) and held_fields >= grantable_fields


def has_requested_access(requirements: list[dict[str, Any]], held: set[str]) -> bool:
    """True when the requester already holds a way for every requirement, so there is nothing to grant.

    Strict on purpose: a wrong True turns away someone without the access, a wrong False only runs the evaluation.
    """
    return bool(requirements) and all(_is_met(req, held) for req in requirements)


def _requirement_label(req: dict[str, Any]) -> str:
    level = req.get("level") or ("scope" if req["target_kind"] == "scope" else "record")
    ids = ", ".join(req["target_external_ids"])
    return f"{req['permission']} on {req['target_kind']} {req['target_name']} ({ids}), {level} level"


def _offered_ways(req: dict[str, Any], held: set[str]) -> list[dict[str, Any]]:
    """The ways to show the agent: those that give just the request, and those the requester already holds.

    A higher permission is offered only when nothing gives just the request. A way that opens every record is never
    offered, unless that is the request.
    """
    ways = req.get("ways") or []
    wanted = "" if any(not way["excess"] for way in ways) else "level"
    return [way for way in ways if way["excess"] == wanted or way["subject_external_id"] in held]


def _format_way(way: dict[str, Any], held: set[str]) -> str:
    perm = f"{way['permission']} ({way['extra_note']})" if way.get("extra_note") else way["permission"]
    via = f" [{way['via']}]" if way.get("via") else ""
    holds = way["subject_external_id"] in held
    already = " [REQUESTER ALREADY HOLDS THIS]" if holds else ""
    more = " [GIVES MORE THAN REQUESTED]" if way["excess"] else ""
    return f'    - {way["attach"]} "{way["subject_name"]}" ({way["subject_external_id"]}), {perm}{via}{more}{already}'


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
    lines.append(
        "A way marked GIVES MORE THAN REQUESTED is listed only because no way gives just the request, or because the "
        "requester already holds it. Pick the one that gives the least extra access."
    )
    for index, req in enumerate(requirements, start=1):
        ways = _offered_ways(req, held)
        status = " [ALREADY MET: the requester holds one of these ways]" if _held_ways(req, held) else ""
        prefix = f"Requirement {index} of {len(requirements)}: " if len(requirements) > 1 else "Requirement: "
        lines.append(f"{prefix}{_requirement_label(req)}{status}")
        if not ways:
            lines.append("    (no existing way gives this permission without opening every record)")
        lines += [_format_way(way, held) for way in ways]
    return "\n".join(lines) + "\n\n"


async def fetch_grant_ways(
    app: str, *, tenant_id: str, scope_external_id: str, resource_external_ids: list[str], permission: str
) -> list[GrantWay]:
    """Every holder of a permission that gives the requested one, on the scope or the requested resources."""
    type_id = scope_external_id.strip()
    if not type_id:
        return []

    rows = await read_graph(
        tenant_id,
        _GRANT_WAYS_QUERY,
        {
            "scope_external_id": type_id,
            "resource_external_ids": resource_external_ids,
            "permissions": sorted(
                {
                    *record_permissions_giving(app, permission),
                    object_permission_for(permission),
                    field_permission_for(permission),
                }
                - {""}
            ),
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
