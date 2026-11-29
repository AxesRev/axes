"""Resolve a Slack user into an Axes ``Requester``.

Slack is the employee identity Axes trusts. The Slack bot (message events) and the MCP
server (Sign in with Slack) both get a Slack user id and team id, and resolve them here:
team -> tenant, Slack user -> UserIdentity, plus the linked GitHub account.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from common.agent_runs import Requester
from common.models import AppIntegration, OAuthState, UserIdentity

logger = logging.getLogger(__name__)

_OAUTH_STATE_TTL = timedelta(minutes=5)


@dataclass(frozen=True)
class GithubLinkRequired:
    """The user must link their GitHub account at ``connect_url`` before the agent can act for them."""

    connect_url: str


async def slack_integration_for_team(session: AsyncSession, team_id: str) -> AppIntegration | None:
    return await session.scalar(
        select(AppIntegration).where(
            AppIntegration.app_name == "slack",
            AppIntegration.config["team_id"].astext == team_id,
        )
    )


async def _get_or_create_identity(session: AsyncSession, *, slack_user_id: str, tenant_id: str) -> UserIdentity:
    identity = await session.scalar(select(UserIdentity).where(UserIdentity.slack_user_id == slack_user_id))
    if identity is not None:
        return identity
    identity = UserIdentity(slack_user_id=slack_user_id, tenant_id=tenant_id, extra_app_data={})
    session.add(identity)
    await session.commit()
    logger.info("slack_user_identity_created slack_user_id=%s tenant_id=%s", slack_user_id, tenant_id)
    return identity


async def _github_installation_id(session: AsyncSession, tenant_id: str) -> str:
    installation = await session.scalar(
        select(AppIntegration).where(AppIntegration.tenant_id == tenant_id, AppIntegration.app_name == "github")
    )
    return str(installation.config["installation_id"]) if installation is not None else ""


async def _github_connect_url(session: AsyncSession, *, slack_user_id: str, integrations_public_url: str) -> str:
    token = secrets.token_urlsafe(32)
    session.add(OAuthState(token=token, slack_user_id=slack_user_id, expires_at=datetime.now(UTC) + _OAUTH_STATE_TTL))
    await session.commit()
    return f"{integrations_public_url}/app_integrations/github/start?token={token}"


async def resolve_slack_requester(
    session: AsyncSession,
    *,
    slack_user_id: str,
    team_id: str,
    email: str,
    integrations_public_url: str,
) -> Requester | GithubLinkRequired | None:
    """Resolve a Slack user, or None when no tenant installed Axes in that workspace."""
    integration = await slack_integration_for_team(session, team_id)
    if integration is None:
        return None
    identity = await _get_or_create_identity(session, slack_user_id=slack_user_id, tenant_id=integration.tenant_id)

    github = identity.extra_app_data.get("github", {})
    if not (github.get("user_id") and github.get("email")):
        connect_url = await _github_connect_url(
            session, slack_user_id=slack_user_id, integrations_public_url=integrations_public_url
        )
        logger.info("identity_not_linked slack_user_id=%s", slack_user_id)
        return GithubLinkRequired(connect_url=connect_url)

    return Requester(
        tenant_id=identity.tenant_id,
        slack_user_id=slack_user_id,
        email=email,
        github_user_id=str(github["user_id"]),
        github_email=github["email"],
        github_installation_id=await _github_installation_id(session, identity.tenant_id),
    )
