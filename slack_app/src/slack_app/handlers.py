"""Slack event handlers."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from langgraph_sdk import get_client

from common.agent_runs import create_thread_id, find_thread_id, stream_replies
from common.slack_identity import resolve_slack_requester
from slack_app.client import fetch_user_email, post_message
from slack_app.config import slack_settings
from slack_app.db import session_scope

logger = logging.getLogger(__name__)

_SLACK_CHANNEL_META = "slack_channel"
_SLACK_THREAD_TS_META = "slack_thread_ts"


def _slack_thread_metadata(channel: str, thread_ts: str) -> dict[str, str]:
    return {_SLACK_CHANNEL_META: channel, _SLACK_THREAD_TS_META: thread_ts}


_ERROR_REPLY = "Sorry, I encountered an error processing your request. Please try again."


async def handle_message_event(event: dict[str, Any], *, team_id: str | None = None) -> None:
    """Handle an incoming Slack message by invoking the LangGraph agent.

    Threading behaviour:
    - A **top-level message** (no ``thread_ts`` in the event) always starts a
      brand-new LangGraph thread and opens a new Slack reply-thread.
    - A **thread reply** (``thread_ts`` present) continues the LangGraph thread
      that was created when the parent Slack message arrived.  If no LangGraph
      thread is found for that Slack thread, the reply is silently ignored.

    Args:
        event: The raw Slack event payload.
    """
    user_id: str | None = event.get("user")
    if not user_id:
        return

    resolved_team_id = team_id or event.get("team")
    if not isinstance(resolved_team_id, str) or not resolved_team_id:
        logger.debug("Ignoring Slack message without team_id for user %s", user_id)
        return

    text: str = event.get("text", "")
    channel: str = event.get("channel", "")
    ts: str = event.get("ts", "")
    thread_ts: str | None = event.get("thread_ts")

    # Skip bot messages to prevent feedback loops.
    if event.get("bot_id"):
        return

    # Determine whether this is a top-level message or a thread reply.
    is_thread_reply: bool = thread_ts is not None and thread_ts != ts

    if is_thread_reply:
        reply_thread_ts: str = thread_ts  # type: ignore[assignment]
    else:
        # Top-level message — a new Slack thread will be opened by replying with
        # thread_ts=ts, so the root message becomes the thread parent.
        reply_thread_ts = ts

    logger.info("Received message from %s in channel %s: %s", user_id, channel, text)

    async with session_scope() as session:
        resolution = await resolve_slack_requester(
            session,
            slack_user_id=user_id,
            team_id=resolved_team_id,
            integrations_public_url=slack_settings.integrations_public_url,
        )

    if not resolution.workspace_registered:
        logger.info(
            "Ignoring Slack message from unregistered workspace team_id=%s user=%s",
            resolved_team_id,
            user_id,
        )
        return
    bot_token = resolution.bot_token
    if not bot_token:
        logger.info(
            "Ignoring Slack message without a bot token team_id=%s user=%s",
            resolved_team_id,
            user_id,
        )
        return

    client = get_client(url=slack_settings.LANGGRAPH_API_URL, headers={"X-Slack-User-ID": user_id})
    thread_metadata = _slack_thread_metadata(channel, reply_thread_ts)
    thread_id: str | None = None

    if is_thread_reply:
        thread_id = await find_thread_id(client, thread_metadata)
        if thread_id is None:
            logger.debug("Ignoring reply in untracked thread %s (channel %s)", reply_thread_ts, channel)
            return
        logger.info("Continuing thread %s for Slack thread %s", thread_id, reply_thread_ts)

    if resolution.requester is None:
        await post_message(
            channel=channel,
            text=(
                "Before I can act on your behalf, I need to know your GitHub account. "
                f"Please connect it here: {resolution.connect_url}"
            ),
            thread_ts=reply_thread_ts,
            bot_token=bot_token,
        )
        return

    slack_email = await fetch_user_email(user_id, bot_token=bot_token) or ""
    requester = replace(resolution.requester, email=slack_email)

    if thread_id is None:
        thread_id = await create_thread_id(client, {"channel": "slack", **thread_metadata})
        logger.info(
            "Created new LangGraph thread %s for Slack thread %s (user %s)",
            thread_id,
            reply_thread_ts,
            user_id,
        )

    try:
        posted_replies = 0
        async for reply_text in stream_replies(client, thread_id=thread_id, requester=requester, text=text):
            await post_message(
                channel=channel,
                text=reply_text,
                thread_ts=reply_thread_ts,
                bot_token=bot_token,
            )
            posted_replies += 1

        if posted_replies == 0:
            logger.warning("Run produced no Slack replies for user %s thread %s", user_id, thread_id)
            await post_message(channel=channel, text=_ERROR_REPLY, thread_ts=reply_thread_ts, bot_token=bot_token)
    except Exception:
        logger.exception("Error invoking LangGraph agent for user %s", user_id)
        await post_message(channel=channel, text=_ERROR_REPLY, thread_ts=reply_thread_ts, bot_token=bot_token)
