"""Permission detection subgraph (Jev): scope, instance flag, optional instance, permission type, grant ways."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.messages import AIMessage
from langgraph.graph import StateGraph
from langgraph.runtime import Runtime
from typesafe_sdk import AsyncTypeSafeClient, Noul

from common.graph_schema import SCOPE_KIND_OBJECT, SCOPE_KIND_SYSTEM_PERMISSION
from common.permissions import PERMISSION_ENABLED, PERMISSION_TYPES_BY_APP
from examples.react_agent.context import Context
from examples.react_agent.grant_ways import build_grant_requirements, fetch_grant_ways, format_grant_requirements
from examples.react_agent.graph_db import read_graph
from examples.react_agent.graph_schema_prompt import build_graph_schema_block
from examples.react_agent.jev_tournament import TournamentOption, jev_choice_tournament
from examples.react_agent.state import ResourceInstanceOption, ScopeOption, State
from examples.react_agent.user_context_models import UserContextData
from examples.react_agent.user_context_prompt import build_user_context_block

logger = logging.getLogger(__name__)

JEV_MODEL = "jev-latest"
_NOUL_TRUE_THRESHOLD = 0.5
_SCOPE_INSTRUCTIONS = (
    "Which catalog scope is this access request about? "
    "Pick an object type (Campaign, repository, …) for access to records, or a system permission "
    "(API Enabled, Export Reports, …) for an org-wide ability. Never a single record or repo instance."
)
_RESOURCE_INSTANCE_INSTRUCTIONS = (
    "Which specific resource instance is this access request about? Pick the named record or repository, not the type."
)
_PERMISSION_TYPE_INSTRUCTIONS = (
    "Which permission type does this access request need on the selected scope or instance? "
    "Pick the single level of access the user asked for (read, edit, push, …), not a profile or group."
)
_SPECIFIC_INSTANCE_INSTRUCTIONS = (
    "The user asked for access to a specific named resource instance "
    "(a particular repository, Campaign record, or similar), not only a scope."
)

_SCOPES_QUERY = """
MATCH (t:Tenant {external_id: $tenant_id})<-[:BELONGS_TO]-(c:AppConnection)
      <-[:BELONGS_TO]-(rt:Scope)
WHERE size($apps) = 0 OR c.app IN $apps
RETURN c.app AS app, rt.name AS name, rt.external_id AS external_id, rt.kind AS kind
ORDER BY c.app, rt.name
"""

_RESOURCE_INSTANCES_QUERY = """
MATCH (t:Tenant {external_id: $tenant_id})<-[:BELONGS_TO]-(c:AppConnection)
      <-[:BELONGS_TO]-(rt:Scope {external_id: $scope_external_id})
MATCH (r:Resource)-[:IN_SCOPE]->(rt)
RETURN c.app AS app,
       r.external_id AS external_id,
       r.name AS name,
       r.uri AS uri,
       r.kind AS kind
ORDER BY r.name, r.uri, r.external_id
"""


@dataclass
class PermissionDetectionInput:
    """Parent channels this subgraph may read."""

    user_request: str = field(default="")
    user_contexts: list[UserContextData] = field(default_factory=list)
    selected_apps: list[str] = field(default_factory=list)
    doc_corpus_context: str = field(default="")
    graph_schema: str = field(default="")


@dataclass
class PermissionDetectionOutput:
    """Detected target and the permission type requested on it."""

    scope: str | None = None
    scope_external_id: str | None = None
    specific_resource_requested: bool = False
    requested_objects: list[ResourceInstanceOption] = field(default_factory=list)
    permission_type: str | None = None
    grant_ways: str = ""
    grant_requirements: list[dict[str, Any]] = field(default_factory=list)


def _jev_api_key() -> str:
    return os.environ.get("JEV_API_KEY", "").strip() or os.environ.get("TYPESAFE_API_KEY", "").strip()


def parse_scope_rows(rows: list[dict[str, Any]]) -> list[ScopeOption]:
    options: list[ScopeOption] = []
    seen: set[str] = set()
    for row in rows:
        app = str(row.get("app") or "").strip()
        name = str(row.get("name") or "").strip()
        external_id = str(row.get("external_id") or "").strip()
        if not app or not name or not external_id:
            continue
        if external_id in seen:
            continue
        seen.add(external_id)
        kind = str(row.get("kind") or "").strip() or SCOPE_KIND_OBJECT
        options.append(ScopeOption(app=app, name=name, external_id=external_id, kind=kind))
    return options


def parse_resource_instance_rows(rows: list[dict[str, Any]]) -> list[ResourceInstanceOption]:
    options: list[ResourceInstanceOption] = []
    seen: set[str] = set()
    for row in rows:
        external_id = str(row.get("external_id") or "").strip()
        if not external_id or external_id in seen:
            continue
        seen.add(external_id)
        name = str(row.get("name") or "").strip() or external_id
        options.append(
            ResourceInstanceOption(
                app=str(row.get("app") or "").strip(),
                name=name,
                uri=str(row.get("uri") or "").strip(),
                external_id=external_id,
                kind=str(row.get("kind") or "").strip(),
            )
        )
    return options


def scope_tournament_option(option: ScopeOption) -> TournamentOption[ScopeOption]:
    return TournamentOption(
        option_id=option.external_id,
        name=option.name,
        description=(
            f"{option.app} system permission {option.name}"
            if option.kind == SCOPE_KIND_SYSTEM_PERMISSION
            else f"{option.app} object type {option.name}"
        ),
        payload=option,
    )


def resource_instance_tournament_option(
    option: ResourceInstanceOption,
) -> TournamentOption[ResourceInstanceOption]:
    uri = option.uri or option.external_id
    return TournamentOption(
        option_id=option.external_id,
        name=option.name,
        description=f"{option.app} {option.kind or 'resource'} instance {option.name} ({uri})",
        payload=option,
    )


def build_jev_state(state: State) -> str:
    sections = [
        "User access request:",
        state.user_request.strip() or "(empty)",
        "",
        f"Selected apps: {', '.join(state.selected_apps) if state.selected_apps else '(none)'}",
    ]
    if state.scope:
        sections.extend(["", f"Selected scope: {state.scope}"])
    if state.requested_objects:
        names = ", ".join(obj.name for obj in state.requested_objects)
        sections.extend(["", f"Selected resource instances: {names}"])
    user_context = build_user_context_block(state.user_contexts).strip()
    if user_context:
        sections.extend(["", user_context])
    docs = state.doc_corpus_context.strip()
    if docs:
        sections.extend(["", "Documentation snippets:", docs])
    schema = build_graph_schema_block(state.graph_schema).strip()
    if schema:
        sections.extend(["", schema])
    return "\n".join(sections)


def noul_to_bool(value: float) -> bool:
    return value >= _NOUL_TRUE_THRESHOLD


async def _ask_specific_instance(client: AsyncTypeSafeClient, state_text: str) -> float:
    response = await client.system_one(
        state=state_text,
        questions={
            "specific_resource_requested": Noul(instructions=_SPECIFIC_INSTANCE_INSTRUCTIONS),
        },
    )
    return float(response.nouls["specific_resource_requested"].noul)


def _as_scope_options(raw: list[ScopeOption] | list[dict[str, Any]]) -> list[ScopeOption]:
    options: list[ScopeOption] = []
    for item in raw:
        if isinstance(item, ScopeOption):
            options.append(item)
            continue
        parsed = parse_scope_rows([item])
        options.extend(parsed)
    return options


async def load_scopes(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
    tenant_id = runtime.context.tenant_id.strip()
    if not tenant_id:
        logger.warning("load_scopes: empty tenant_id")
        return {"scopes": []}

    rows = await read_graph(
        tenant_id,
        _SCOPES_QUERY,
        {"tenant_id": tenant_id, "apps": list(state.selected_apps)},
    )
    options = parse_scope_rows(rows)
    logger.info(
        "load_scopes: tenant=%s apps=%s count=%s",
        tenant_id,
        state.selected_apps,
        len(options),
    )
    return {"scopes": options}


async def select_scope(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
    options = _as_scope_options(state.scopes)
    if not options:
        logger.warning("select_scope: no scopes")
        return {
            "scope": None,
            "scope_external_id": None,
            "specific_resource_requested": False,
        }

    api_key = _jev_api_key()
    if not api_key:
        raise RuntimeError("JEV_API_KEY or TYPESAFE_API_KEY is required for permission detection")

    state_text = build_jev_state(state)
    async with AsyncTypeSafeClient(api_key=api_key, model=JEV_MODEL) as client:
        noul_task = asyncio.create_task(_ask_specific_instance(client, state_text))
        try:
            pick = await jev_choice_tournament(
                client,
                state_text=state_text,
                options=[scope_tournament_option(option) for option in options],
                instructions=_SCOPE_INSTRUCTIONS,
                question_id="scope",
            )
            noul = await noul_task
        finally:
            if not noul_task.done():
                noul_task.cancel()

    scope = pick.key if pick is not None else None
    scope_external_id = pick.option.payload.external_id if pick is not None else None
    specific = noul_to_bool(noul)
    logger.info(
        "select_scope: scope=%s specific_resource_requested=%s noul=%.3f",
        scope,
        specific,
        noul,
    )
    return {
        "scope": scope,
        "scope_external_id": scope_external_id,
        "specific_resource_requested": specific,
    }


async def select_resource_instance(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
    tenant_id = runtime.context.tenant_id.strip()
    type_id = (state.scope_external_id or "").strip()
    if not tenant_id or not type_id:
        logger.warning("select_resource_instance: missing tenant or scope")
        return {"requested_objects": []}

    rows = await read_graph(
        tenant_id,
        _RESOURCE_INSTANCES_QUERY,
        {"tenant_id": tenant_id, "scope_external_id": type_id},
    )
    instances = parse_resource_instance_rows(rows)
    logger.info("select_resource_instance: type=%s count=%s", type_id, len(instances))
    if not instances:
        return {"requested_objects": []}

    api_key = _jev_api_key()
    if not api_key:
        raise RuntimeError("JEV_API_KEY or TYPESAFE_API_KEY is required for permission detection")

    async with AsyncTypeSafeClient(api_key=api_key, model=JEV_MODEL) as client:
        pick = await jev_choice_tournament(
            client,
            state_text=build_jev_state(state),
            options=[resource_instance_tournament_option(instance) for instance in instances],
            instructions=_RESOURCE_INSTANCE_INSTRUCTIONS,
            question_id="resource_instance",
        )

    requested_objects = [pick.option.payload] if pick is not None else []
    logger.info("select_resource_instance: requested_objects=%s", requested_objects)
    return {"requested_objects": requested_objects}


def permission_type_tournament_option(app: str, permission: str) -> TournamentOption[str]:
    description = PERMISSION_TYPES_BY_APP.get(app, {}).get(permission, "")
    return TournamentOption(
        option_id=permission,
        name=permission,
        description=f"{app} permission {permission}: {description}".strip(" :"),
        payload=permission,
    )


def _selected_scope(state: State) -> ScopeOption | None:
    return next(
        (option for option in _as_scope_options(state.scopes) if option.external_id == state.scope_external_id),
        None,
    )


def _selected_type_app(state: State) -> str:
    scope = _selected_scope(state)
    return scope.app if scope else ""


def permission_types_for_scope(app: str, kind: str) -> list[str]:
    """System permissions are only ever 'enabled'; object scopes never are."""
    permission_types = list(PERMISSION_TYPES_BY_APP.get(app, {}))
    if kind == SCOPE_KIND_SYSTEM_PERMISSION:
        return [p for p in permission_types if p == PERMISSION_ENABLED]
    return [p for p in permission_types if p != PERMISSION_ENABLED]


async def load_permission_types(state: State) -> dict[str, Any]:
    scope = _selected_scope(state)
    app = scope.app if scope else ""
    permission_types = permission_types_for_scope(app, scope.kind if scope else SCOPE_KIND_OBJECT)
    if not permission_types:
        logger.warning("load_permission_types: no permission types for app=%s", app)
    logger.info("load_permission_types: app=%s permission_types=%s", app, permission_types)
    return {"permission_types": permission_types}


async def select_permission_type(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
    if not state.permission_types:
        logger.warning("select_permission_type: no permission types")
        return {"permission_type": None}
    if len(state.permission_types) == 1:
        logger.info("select_permission_type: only option permission_type=%s", state.permission_types[0])
        return {"permission_type": state.permission_types[0]}

    api_key = _jev_api_key()
    if not api_key:
        raise RuntimeError("JEV_API_KEY or TYPESAFE_API_KEY is required for permission detection")

    app = _selected_type_app(state)
    async with AsyncTypeSafeClient(api_key=api_key, model=JEV_MODEL) as client:
        pick = await jev_choice_tournament(
            client,
            state_text=build_jev_state(state),
            options=[permission_type_tournament_option(app, permission) for permission in state.permission_types],
            instructions=_PERMISSION_TYPE_INSTRUCTIONS,
            question_id="permission_type",
        )

    permission_type = pick.option.payload if pick is not None else None
    logger.info("select_permission_type: permission_type=%s", permission_type)
    return {"permission_type": permission_type}


async def load_grant_ways(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
    """Load existing profile/group grant paths for the detected type or instance and permission."""
    ways = await fetch_grant_ways(
        tenant_id=runtime.context.tenant_id,
        scope_external_id=state.scope_external_id or "",
        resource_external_ids=[obj.external_id for obj in state.requested_objects],
        permissions=[state.permission_type] if state.permission_type else [],
    )
    logger.info(
        "load_grant_ways: type=%s requested_objects=%s permission_type=%s ways=%s",
        state.scope_external_id,
        [obj.external_id for obj in state.requested_objects],
        state.permission_type,
        len(ways),
    )
    scope = _selected_scope(state)
    requirements = build_grant_requirements(
        ways,
        app=scope.app if scope else "",
        scope_external_id=state.scope_external_id or "",
        scope_name=state.scope or "",
        resources=[(obj.external_id, obj.name) for obj in state.requested_objects],
        permission=state.permission_type or "",
    )
    logger.info(
        "load_grant_ways: requirements=%s",
        [(req.target_kind, req.target_name, len(req.ways)) for req in requirements],
    )
    # Groups include nested-group inheritance, so access through a parent group counts as held.
    held = {item.external_id for ctx in state.user_contexts for item in [*ctx.groups, *ctx.profiles]}
    return {
        "grant_ways": format_grant_requirements(requirements, held),
        "grant_requirements": [req.as_state() for req in requirements],
    }


def route_after_select_scope(
    state: State,
) -> Literal["select_resource_instance", "load_permission_types", "__end__"]:
    if not state.scope:
        return "__end__"
    scope = _selected_scope(state)
    # System permissions have no records to pick.
    if state.specific_resource_requested and (scope is None or scope.kind != SCOPE_KIND_SYSTEM_PERMISSION):
        return "select_resource_instance"
    return "load_permission_types"


def make_permission_detection_graph():
    builder = StateGraph(
        State,
        input_schema=PermissionDetectionInput,
        output_schema=PermissionDetectionOutput,
        context_schema=Context,
    )
    builder.add_node("load_scopes", load_scopes)
    builder.add_node("select_scope", select_scope)
    builder.add_node("select_resource_instance", select_resource_instance)
    builder.add_node("load_permission_types", load_permission_types)
    builder.add_node("select_permission_type", select_permission_type)
    builder.add_node("load_grant_ways", load_grant_ways)
    builder.add_edge("__start__", "load_scopes")
    builder.add_edge("load_scopes", "select_scope")
    builder.add_conditional_edges(
        "select_scope",
        route_after_select_scope,
        ["select_resource_instance", "load_permission_types", "__end__"],
    )
    builder.add_edge("select_resource_instance", "load_permission_types")
    builder.add_edge("load_permission_types", "select_permission_type")
    builder.add_edge("select_permission_type", "load_grant_ways")
    builder.add_edge("load_grant_ways", "__end__")
    return builder.compile(name="Required Permission Agent")


def make_permission_detection_node(compiled):
    """Run detection and copy its fields onto the parent state."""

    async def run_permission_detection(state: State, runtime: Runtime[Context]) -> dict[str, Any]:
        result = await compiled.ainvoke(state, context=runtime.context)
        # Absent when select_resource_instance didn't run (scope-only requests such as a system permission).
        requested_objects = result.get("requested_objects") or []
        payload = {
            "scope": result.get("scope"),
            "specific_resource_requested": bool(result.get("specific_resource_requested")),
            "requested_objects": [dataclasses.asdict(obj) for obj in requested_objects],
            "permission_type": result.get("permission_type"),
        }
        return {
            "scope": payload["scope"],
            "scope_external_id": result.get("scope_external_id"),
            "requested_objects": requested_objects,
            "permission_type": payload["permission_type"],
            "grant_ways": result.get("grant_ways") or "",
            "grant_requirements": result.get("grant_requirements") or [],
            "messages": [AIMessage(content=json.dumps(payload, separators=(",", ":")))],
        }

    return run_permission_detection
