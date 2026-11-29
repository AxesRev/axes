"""Channel-neutral pieces for running the Axes access-request agent.

Slack and MCP are channel adapters around the same LangGraph ``agent`` run: each resolves
a ``Requester`` from its own trusted identity and drives the run with these helpers. The
graph only ever sees ``Requester.run_config()``, so every channel looks the same to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from langgraph_sdk.client import LangGraphClient
    from langgraph_sdk.schema import Config, Run, RunStatus

AGENT_ASSISTANT_ID = "agent"

# Graph nodes whose AI messages are the agent's replies to the requester.
OUTPUT_NODES = frozenset(
    {"respond_unsupported_app", "permission_detection", "access_request_evaluation", "access_grant_execution"}
)

TERMINAL_RUN_STATUSES: frozenset[RunStatus] = frozenset({"success", "error", "timeout", "interrupted"})

Decision = Literal["approved", "denied", "no_permission_detected", "unsupported_app", "no_reply"]


@dataclass(frozen=True)
class Requester:
    """The person asking for access, as every channel hands it to the agent."""

    tenant_id: str
    slack_user_id: str
    email: str
    github_user_id: str
    github_email: str
    github_installation_id: str

    def run_config(self) -> Config:
        return {
            "configurable": {
                "slack_user_id": self.slack_user_id,
                "slack_email": self.email,
                "tenant_id": self.tenant_id,
                "github_user_id": self.github_user_id,
                "github_email": self.github_email,
                "github_installation_id": self.github_installation_id,
            }
        }


class DetectedRequirement(TypedDict):
    """One part of the requested access, as permission_detection reports it."""

    permission: str
    level: str
    target_kind: str
    target_name: str
    target_external_ids: list[str]
    ways: int
    """How many profiles/groups can provide it."""


@dataclass(frozen=True)
class AccessOutcome:
    """What a finished run decided, read from the replies it produced."""

    decision: Decision
    replies: list[str]
    requirements: list[DetectedRequirement] = field(default_factory=list)
    justification: str = ""
    grant_result: str = ""


def _message_text(message: dict[str, Any]) -> str:
    content: str | list[str | dict[str, Any]] = message["content"]
    if isinstance(content, str):
        return content.strip()
    return "".join(block if isinstance(block, str) else block.get("text", "") for block in content).strip()


def _ai_texts(messages: list[dict[str, Any]]) -> list[str]:
    return [text for message in messages if message["type"] == "ai" and (text := _message_text(message))]


def replies_from_updates(updates: dict[str, Any]) -> list[str]:
    """Replies in one ``updates`` stream event: AI messages written by output nodes."""
    return [
        reply
        for node, update in updates.items()
        if node in OUTPUT_NODES and update
        for reply in _ai_texts(update.get("messages", []))
    ]


def replies_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    """Replies of the latest run: AI messages after the last human message."""
    last_human = max((i for i, message in enumerate(messages) if message["type"] == "human"), default=-1)
    return _ai_texts(messages[last_human + 1 :])


def outcome_from_replies(replies: list[str]) -> AccessOutcome:
    """Read the decision from the replies the output nodes post.

    permission_detection posts ``{"requirements": [...]}``, access_request_evaluation posts
    ``{"should_grant": ..., "justification": ...}``, access_grant_execution and
    respond_unsupported_app post plain text.
    """
    requirements: list[DetectedRequirement] | None = None
    evaluation: dict[str, Any] | None = None
    texts: list[str] = []
    for reply in replies:
        payload = _json_object(reply)
        if payload is not None and "requirements" in payload:
            requirements = payload["requirements"]
        elif payload is not None and "should_grant" in payload:
            evaluation = payload
        else:
            texts.append(reply)

    if evaluation is not None:
        return AccessOutcome(
            decision="approved" if evaluation["should_grant"] else "denied",
            replies=replies,
            requirements=requirements or [],
            justification=evaluation["justification"],
            grant_result="\n\n".join(texts) if evaluation["should_grant"] else "",
        )
    if requirements is not None:
        return AccessOutcome(decision="no_permission_detected", replies=replies, requirements=requirements)
    return AccessOutcome(decision="unsupported_app" if texts else "no_reply", replies=replies)


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


async def find_thread_id(client: LangGraphClient, metadata: dict[str, str]) -> str | None:
    threads = await client.threads.search(metadata=metadata, limit=1)
    return threads[0]["thread_id"] if threads else None


async def create_thread_id(client: LangGraphClient, metadata: dict[str, str]) -> str:
    thread = await client.threads.create(metadata=metadata)
    return thread["thread_id"]


def _run_input(text: str) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": text}]}


async def stream_replies(
    client: LangGraphClient, *, thread_id: str, requester: Requester, text: str
) -> AsyncIterator[str]:
    """Run the agent and yield each reply as soon as its node finishes."""
    async for part in client.runs.stream(
        thread_id,
        AGENT_ASSISTANT_ID,
        input=_run_input(text),
        config=requester.run_config(),
        stream_mode="updates",
    ):
        if part.event == "updates":
            for reply in replies_from_updates(part.data):
                yield reply


async def start_run(client: LangGraphClient, *, thread_id: str, requester: Requester, text: str) -> Run:
    """Start the agent in the background."""
    return await client.runs.create(
        thread_id, AGENT_ASSISTANT_ID, input=_run_input(text), config=requester.run_config()
    )


async def wait_for_run(client: LangGraphClient, run: Run, *, timeout_seconds: float) -> None:
    """Wait up to ``timeout_seconds`` for the run to finish; the run itself keeps going after that."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(client.runs.join(run["thread_id"], run["run_id"]), timeout=timeout_seconds)


async def latest_run(client: LangGraphClient, thread_id: str) -> Run | None:
    runs = await client.runs.list(thread_id, limit=1)
    return runs[0] if runs else None


async def latest_replies(client: LangGraphClient, thread_id: str) -> list[str]:
    state = await client.threads.get_state(thread_id)
    values = state["values"]
    assert isinstance(values, dict), "the agent graph state is a mapping"
    return replies_from_messages(values["messages"])
