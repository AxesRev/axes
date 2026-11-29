"""Slack workspace bot-token lookup against the shared RDS."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from common.slack_identity import slack_bot_token, slack_integration_for_team


async def find_slack_bot_token(session: AsyncSession, *, team_id: str) -> str:
    integration = await slack_integration_for_team(session, team_id)
    if integration is None:
        return ""
    return slack_bot_token(integration.config)
