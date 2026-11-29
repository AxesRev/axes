"""Slack channel adapter: Slack messages in, agent replies posted back into the thread."""

from __future__ import annotations

import logging
from typing import Any

from langgraph_sdk import get_client

from common.agent_runs import Requester, create_thread_id, find_thread_id, stream_replies
from common.slack_identity import GithubLinkRequired, resolve_slack_requester
from slack_app.client import fetch_user_email, post_message
from slack_app.config import slack_settings
from slack_app.db import session_scope

logger = logging.getLogger(__name__)

_ERROR_REPLY = "Sorry, I encountered an error processing your request. Please try again."


async def handle_message_event(event: dict[str, Any], *, team_id: str, bot_token: str) -> None:
    """Run the agent for a Slack message and post its replies in the message's thread.

    A top-level message starts a new LangGraph thread. A thread reply continues the
    LangGraph thread created for that Slack thread, and is ignored if there is none.
    """
    user_id: str | None = event.get("user")
    if not user_id or event.get("bot_id"):
        return

    text: str = event["text"]
    channel: str = event["channel"]
    ts: str = event["ts"]
    thread_ts: str = event.get("thread_ts", ts)
    is_thread_reply = thread_ts != ts
    logger.info("Received message from %s in channel %s: %s", user_id, channel, text)

    async def reply(message: str) -> None:
        await post_message(channel=channel, text=message, thread_ts=thread_ts, bot_token=bot_token)

    client = get_client(url=slack_settings.LANGGRAPH_API_URL, headers={"X-Slack-User-ID": user_id})
    thread_metadata = {"slack_channel": channel, "slack_thread_ts": thread_ts}
    thread_id = await find_thread_id(client, thread_metadata) if is_thread_reply else None
    if is_thread_reply and thread_id is None:
        logger.debug("Ignoring reply in untracked thread %s (channel %s)", thread_ts, channel)
        return

    email = await fetch_user_email(user_id, bot_token=bot_token) or ""
    async with session_scope() as session:
        requester = await resolve_slack_requester(
            session,
            slack_user_id=user_id,
            team_id=team_id,
            email=email,
            integrations_public_url=slack_settings.integrations_public_url,
        )
    match requester:
        case None:
            logger.info("Ignoring Slack message from unregistered workspace team_id=%s user=%s", team_id, user_id)
            return
        case GithubLinkRequired(connect_url=connect_url):
            await reply(
                "Before I can act on your behalf, I need to know your GitHub account. "
                f"Please connect it here: {connect_url}"
            )
            return
        case Requester():
            pass

    if thread_id is None:
        thread_id = await create_thread_id(client, {"channel": "slack", **thread_metadata})
        logger.info("Created LangGraph thread %s for Slack thread %s (user %s)", thread_id, thread_ts, user_id)

    posted = 0
    try:
        async for message in stream_replies(client, thread_id=thread_id, requester=requester, text=text):
            await reply(message)
            posted += 1
    except Exception:
        logger.exception("Error invoking LangGraph agent for user %s", user_id)
        await reply(_ERROR_REPLY)
        return
    if posted == 0:
        logger.warning("Run produced no Slack replies for user %s thread %s", user_id, thread_id)
        await reply(_ERROR_REPLY)
