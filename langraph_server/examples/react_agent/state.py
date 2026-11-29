"""Define the state structures for the agent."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

from langchain_core.messages import AnyMessage
from langgraph.graph import add_messages
from langgraph.managed import IsLastStep
from pydantic import BaseModel, Field

from examples.react_agent.user_context_models import UserContextData


@dataclass(frozen=True, slots=True)
class ScopeOption:
    """One catalog scope for the tenant, from a Scope graph node (an object type or a system permission)."""

    app: str
    name: str
    external_id: str
    kind: str = "object"


@dataclass(frozen=True, slots=True)
class ResourceInstanceOption:
    """One concrete resource from a Resource graph node (a repository, a record, …)."""

    app: str
    name: str
    uri: str
    external_id: str
    kind: str


def format_requested_objects(objects: list[ResourceInstanceOption]) -> str:
    """Render the requested resource instances for downstream task prompts."""
    return "\n".join(f"  - {obj.name} ({obj.app} {obj.kind}, uri: {obj.uri}, id: {obj.external_id})" for obj in objects)


class AccessRequestEvaluation(BaseModel):
    """Whether a detected permission request should be granted to the user."""

    should_grant: Annotated[
        bool,
        Field(description="True if the requested permission should be granted to the user; false otherwise."),
    ]
    justification: Annotated[
        str,
        Field(
            description=(
                "Past-tense explanation of why this user should or should not receive the requested permissions. "
                "An audit record of that decision, not instructions to a human or LLM. Name only the requested "
                "permissions. Do not add permissions, licenses, features, or user settings, and do not judge "
                "whether that list is enough, complete, or correct. Ground in eligibility and free-text guidelines "
                "(organisation notes, documentation, graph/tool data about who should have these permissions) — "
                "not in whether the user already has the permission, and not in RBAC exact-match rules. Do not "
                "name or describe other users' permissions, roles, or personal data."
            ),
        ),
    ]


@dataclass
class InputState:
    """Defines the input state for the agent, representing a narrower interface to the outside world.

    This class is used to define the initial state and structure of incoming data.
    """

    messages: Annotated[Sequence[AnyMessage], add_messages] = field(default_factory=list)
    """
    Messages tracking the primary execution state of the agent.

    Typically accumulates a pattern of:
    1. HumanMessage - user input
    2. AIMessage with .tool_calls - agent picking tool(s) to use to collect information
    3. ToolMessage(s) - the responses (or errors) from the executed tools
    4. AIMessage without .tool_calls - agent responding in unstructured format to the user
    5. HumanMessage - user responds with the next conversational turn

    Steps 2-5 may repeat as needed.

    The `add_messages` annotation ensures that new messages are merged with existing ones,
    updating by ID to maintain an "append-only" state unless a message with the same ID is provided.
    """


@dataclass
class State(InputState):
    """Represents the complete state of the agent, extending InputState with additional attributes.

    This class can be used to store any information needed throughout the agent's lifecycle.
    """

    is_last_step: IsLastStep = field(default=False)
    """
    Indicates whether the current step is the last one before the graph raises an error.

    This is a 'managed' variable, controlled by the state machine rather than user code.
    It is set to 'True' when the step count reaches recursion_limit - 1.
    """

    access_evaluation: AccessRequestEvaluation | None = field(default=None)
    """Evaluation of whether the detected permission request should be granted."""

    selected_apps: list[str] = field(default_factory=list)
    """Supported apps chosen for this request (github, salesforce)."""

    user_contexts: list[UserContextData] = field(default_factory=list)
    """Per-app user, group, and permission context loaded from the tenant graph."""

    user_request: str = field(default="")
    """Original Slack request text. Subgraphs seed from this instead of inheriting parent messages."""

    scopes: list[ScopeOption] = field(default_factory=list)
    """Tenant catalog of Scope nodes for the selected apps."""

    scope: str | None = field(default=None)
    """Scope Jev picked from the catalog (Campaign, repository, …)."""

    scope_external_id: str | None = field(default=None)
    """Graph Scope.external_id for the picked type."""

    specific_resource_requested: bool = field(default=False)
    """True when Jev judged that the user named a specific resource instance."""

    requested_objects: list[ResourceInstanceOption] = field(default_factory=list)
    """Resource instances Jev picked when specific instances were requested (full graph objects)."""

    permission_types: list[str] = field(default_factory=list)
    """Permission values for the picked type's app (PERMISSION_TYPES_BY_APP)."""

    permission_type: str | None = field(default=None)
    """Permission type Jev picked from permission_types (read, edit, push, …)."""

    doc_corpus_context: str = field(default="")
    """Semantically retrieved documentation snippets for the current user message (prompt injection)."""

    graph_schema: str = field(default="")
    """Access graph labels, properties, and relationships for Cypher prompts."""

    tenant_agent_context: str = field(default="")
    """Editable tenant-specific instructions loaded from PostgreSQL for access evaluation."""

    grant_ways: str = field(default="")
    """Existing profile/group HAS_PERMISSION paths for the detected type or instance."""

    grant_requirements: list[dict[str, Any]] = field(default_factory=list)
    """Parts of the requested access, all needed together: target_kind, target_name, target_external_ids,
    permission, and subject_ids (profiles/groups any of which meets that part)."""

    peer_analysis: dict[str, str] = field(default_factory=dict)
    """Team name -> "peers with access/peers checked", only for teams passing the peer thresholds."""

    peer_teams_checked: int = field(default=0)
    """How many of the requester's teams peer analysis looked at (0 = no peer data at all)."""
