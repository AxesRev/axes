"""Channel-neutral pieces for running the Axes access-request agent.

Slack and MCP are channel adapters around the same LangGraph ``agent`` run. Each
adapter resolves a ``Requester`` from its own trusted identity, then drives the run
with these helpers. The graph only ever sees ``Requester.run_config()``, so every
channel looks the same from inside it.

The LangGraph client is passed in (``langgraph_sdk.get_client(...)``) so this module
does not depend on the SDK.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

AGENT_ASSISTANT_ID = "agent"

# Graph nodes whose AI messages are the agent's replies to the requester.
OUTPUT_NODES: frozenset[str] = frozenset(
    {"respond_unsupported_app", "permission_detection", "access_request_evaluation", "access_grant_execution"}
)

TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"success", "error", "timeout", "interrupted"})


@dataclass(frozen=True)
class Requester:
    """The person asking for access, as every channel hands it to the agent."""

    tenant_id: str
    slack_user_id: str
    email: str = ""
    github_user_id: str = ""
    github_email: str = ""
    github_installation_id: str = ""

    def run_config(self) -> dict[str, Any]:
        """The run config the graph reads its Context from."""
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

    def langgraph_headers(self) -> dict[str, str]:
        return {"X-Slack-User-ID": self.slack_user_id}


# --- replies -------------------------------------------------------------------------------


def _message_content(message: dict[str, Any]) -> str:
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text", "")))
        return "".join(parts).strip()
    return str(content)


def ai_message_contents(node_update: dict[str, Any]) -> list[str]:
    """Return every AI message with text from a node update, in order."""
    messages = node_update.get("messages")
    if not isinstance(messages, list):
        return []

    contents: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("type") != "ai":
            continue
        content = _message_content(message)
        if content:
            contents.append(content)
    return contents


def _has_nested_messages(payload: dict[str, Any]) -> bool:
    for key, value in payload.items():
        if key == "messages" or not isinstance(value, dict):
            continue
        if "messages" in value or _has_nested_messages(value):
            return True
    return False


def _collect_output_updates(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect the innermost message lists under output nodes."""
    collected: list[dict[str, Any]] = []

    def walk(payload: dict[str, Any], active_output: str | None = None) -> None:
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            current_output = key if key in OUTPUT_NODES else active_output
            walk(value, current_output)
            if current_output is not None and "messages" in value and not _has_nested_messages(value):
                collected.append(value)

    walk(data)
    return collected


def replies_from_updates(data: dict[str, Any]) -> list[str]:
    """Extract every completed reply from a LangGraph ``updates`` stream event."""
    replies: list[str] = []
    for node_update in _collect_output_updates(data):
        replies.extend(ai_message_contents(node_update))
    return replies


def replies_from_state(values: dict[str, Any]) -> list[str]:
    """Replies of the latest run: the AI messages after the last human message in thread state."""
    messages = values.get("messages")
    if not isinstance(messages, list):
        return []
    last_human = -1
    for index, message in enumerate(messages):
        if isinstance(message, dict) and message.get("type") == "human":
            last_human = index
    return ai_message_contents({"messages": messages[last_human + 1 :]})


# --- outcome -------------------------------------------------------------------------------


@dataclass
class AccessOutcome:
    """What a finished run decided, read from the replies it produced."""

    decision: str
    """approved | denied | no_permission_detected | unsupported_app | no_reply"""
    replies: list[str] = field(default_factory=list)
    requirements: list[dict[str, Any]] = field(default_factory=list)
    justification: str = ""
    grant_result: str = ""


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def outcome_from_replies(replies: list[str]) -> AccessOutcome:
    """Read the decision from the replies the output nodes post.

    permission_detection posts ``{"requirements": [...]}``, access_request_evaluation posts
    ``{"should_grant": ..., "justification": ...}``, access_grant_execution posts its final text,
    and respond_unsupported_app posts plain text without either JSON reply.
    """
    outcome = AccessOutcome(decision="no_reply", replies=list(replies))
    if not replies:
        return outcome

    detected = False
    evaluated: bool | None = None
    free_text: list[str] = []
    for reply in replies:
        payload = _json_object(reply)
        if payload is not None and "requirements" in payload:
            detected = True
            requirements = payload.get("requirements")
            outcome.requirements = requirements if isinstance(requirements, list) else []
        elif payload is not None and "should_grant" in payload:
            evaluated = bool(payload.get("should_grant"))
            outcome.justification = str(payload.get("justification") or "")
        else:
            free_text.append(reply)

    if evaluated is True:
        outcome.decision = "approved"
        outcome.grant_result = "\n\n".join(free_text)
    elif evaluated is False:
        outcome.decision = "denied"
    elif detected:
        outcome.decision = "no_permission_detected"
    else:
        outcome.decision = "unsupported_app"
    return outcome


# --- LangGraph threads and runs ------------------------------------------------------------


async def find_thread_id(client: Any, metadata: dict[str, str]) -> str | None:
    threads = await client.threads.search(metadata=metadata, limit=1)
    if not threads:
        return None
    return threads[0]["thread_id"]


async def create_thread_id(client: Any, metadata: dict[str, str]) -> str:
    thread = await client.threads.create(metadata=metadata)
    return thread["thread_id"]


def _run_input(text: str) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": text}]}


async def stream_replies(client: Any, *, thread_id: str, requester: Requester, text: str) -> AsyncIterator[str]:
    """Run the agent and yield each reply as soon as its node finishes."""
    async for chunk in client.runs.stream(
        thread_id=thread_id,
        assistant_id=AGENT_ASSISTANT_ID,
        input=_run_input(text),
        config=requester.run_config(),
        stream_mode=["updates"],
    ):
        if chunk.event == "updates":
            for reply in replies_from_updates(chunk.data):
                yield reply
        elif chunk.event == "end":
            logger.info("agent_run_stream_end thread_id=%s status=%r", thread_id, (chunk.data or {}).get("status"))


async def start_run(client: Any, *, thread_id: str, requester: Requester, text: str) -> str:
    """Start the agent in the background and return the run id."""
    run = await client.runs.create(
        thread_id,
        AGENT_ASSISTANT_ID,
        input=_run_input(text),
        config=requester.run_config(),
    )
    return run["run_id"]


async def wait_for_run(client: Any, *, thread_id: str, run_id: str, timeout_seconds: float) -> None:
    """Wait up to ``timeout_seconds`` for the run to finish. The run keeps going after a timeout."""
    if timeout_seconds <= 0:
        return
    try:
        await asyncio.wait_for(client.runs.join(thread_id, run_id), timeout=timeout_seconds)
    except TimeoutError:
        return


async def latest_run(client: Any, thread_id: str) -> dict[str, Any] | None:
    runs = await client.runs.list(thread_id, limit=1)
    return runs[0] if runs else None


async def thread_replies(client: Any, thread_id: str) -> list[str]:
    state = await client.threads.get_state(thread_id)
    values = state.get("values") if isinstance(state, dict) else None
    return replies_from_state(values if isinstance(values, dict) else {})
