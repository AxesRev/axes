"""Prompt helpers for graph-backed user context."""

from __future__ import annotations

from collections.abc import Sequence

from examples.react_agent.user_context_models import UserContextData


def build_user_context_block(user_contexts: Sequence[UserContextData], *, details: bool = False) -> str:
    """The user-context block for system prompts, or empty string. ``details`` adds group and profile names and
    descriptions to their ids."""
    return "\n".join(context.format_for_prompt(details=details) for context in user_contexts)
