"""Static response when the requester already has the requested access."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from examples.react_agent.state import State

EXISTING_ACCESS_MESSAGE = "the requested permission already exists for the user"


async def respond_existing_access(_state: State) -> dict[str, Any]:
    """End the run before evaluation and granting: there is nothing to grant."""
    return {"messages": [AIMessage(content=EXISTING_ACCESS_MESSAGE)]}
