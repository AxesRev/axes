"""Resolve a Slack user into an Axes ``Requester``.

Slack is the employee identity Axes trusts today. The Slack bot (a message event) and
the MCP server (Sign in with Slack) both end up with a Slack user id and team id, and
resolve them here the same way: team -> tenant, Slack user -> UserIdentity, plus the
linked GitHub account.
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

_SLACK_APP_NAME = "slack"
_GITHUB_APP_NAME = "github"
_GITHUB_KEY = "github"
_OAUTH_STATE_TTL_MINUTES = 5


@dataclass
class GithubAccess:
    linked: bool
    tenant_id: str
    github_user_id: str = ""
    github_email: str = ""
    github_installation_id: str = ""
    connect_url: str = ""


@dataclass
class SlackWorkspaceUser:
    identity: UserIdentity
    bot_token: str


def _github_extra(identity: UserIdentity) -> dict[str, str]:
    raw = (identity.extra_app_data or {}).get(_GITHUB_KEY)
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    if raw.get("user_id"):
        result["user_id"] = str(raw["user_id"])
    if raw.get("email"):
        result["email"] = str(raw["email"])
    return result


def slack_bot_token(config: object) -> str:
    if not isinstance(config, dict):
        return ""
    return str(config.get("bot_token") or "").strip()


async def slack_integration_for_team(session: AsyncSession, team_id: str) -> AppIntegration | None:
    result = await session.execute(
        select(AppIntegration).where(
            AppIntegration.app_name == _SLACK_APP_NAME,
            AppIntegration.config["team_id"].astext == team_id,
        )
    )
    return result.scalar_one_or_none()


async def get_or_create_slack_user_identity_for_team(
    *,
    slack_user_id: str,
    team_id: str,
    session: AsyncSession,
) -> SlackWorkspaceUser | None:
    integration = await slack_integration_for_team(session, team_id)
    if integration is None:
        return None

    tenant_id = integration.tenant_id
    bot_token = slack_bot_token(integration.config)
    result = await session.execute(select(UserIdentity).where(UserIdentity.slack_user_id == slack_user_id))
    identity = result.scalar_one_or_none()
    if identity is not None:
        return SlackWorkspaceUser(identity=identity, bot_token=bot_token)

    identity = UserIdentity(slack_user_id=slack_user_id, tenant_id=tenant_id, extra_app_data={})
    session.add(identity)
    await session.commit()
    logger.info(
        "slack_user_identity_created slack_user_id=%s team_id=%s tenant_id=%s",
        slack_user_id,
        team_id,
        tenant_id,
    )
    return SlackWorkspaceUser(identity=identity, bot_token=bot_token)


async def resolve_github_access(
    identity: UserIdentity,
    session: AsyncSession,
    *,
    server_url: str,
) -> GithubAccess:
    slack_user_id = identity.slack_user_id
    github = _github_extra(identity)
    if github.get("user_id") and github.get("email"):
        installation = await session.execute(
            select(AppIntegration).where(
                AppIntegration.tenant_id == identity.tenant_id,
                AppIntegration.app_name == _GITHUB_APP_NAME,
            )
        )
        row = installation.scalar_one_or_none()
        installation_id = ""
        if row is not None:
            raw_id = (row.config or {}).get("installation_id")
            installation_id = str(raw_id) if raw_id else ""
        return GithubAccess(
            linked=True,
            tenant_id=identity.tenant_id,
            github_user_id=github["user_id"],
            github_email=github["email"],
            github_installation_id=installation_id,
        )

    token = secrets.token_urlsafe(32)
    session.add(
        OAuthState(
            token=token,
            slack_user_id=slack_user_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=_OAUTH_STATE_TTL_MINUTES),
        )
    )
    await session.commit()
    connect_url = f"{server_url.rstrip('/')}/app_integrations/github/start?token={token}"
    logger.info("identity_not_linked slack_user_id=%s connect_url=%s", slack_user_id, connect_url)
    return GithubAccess(linked=False, tenant_id=identity.tenant_id, connect_url=connect_url)


@dataclass
class SlackRequesterResolution:
    """Outcome of resolving a Slack user: a Requester, or why there is none."""

    requester: Requester | None = None
    workspace_registered: bool = True
    connect_url: str = ""
    bot_token: str = ""


async def resolve_slack_requester(
    session: AsyncSession,
    *,
    slack_user_id: str,
    team_id: str,
    integrations_public_url: str,
    email: str = "",
) -> SlackRequesterResolution:
    """Resolve a Slack user into a Requester.

    ``workspace_registered`` is False when no tenant installed Axes in that workspace.
    ``connect_url`` is set when the user still has to link their GitHub account.
    """
    workspace = await get_or_create_slack_user_identity_for_team(
        slack_user_id=slack_user_id,
        team_id=team_id,
        session=session,
    )
    if workspace is None:
        return SlackRequesterResolution(workspace_registered=False)

    access = await resolve_github_access(workspace.identity, session, server_url=integrations_public_url)
    if not access.linked:
        return SlackRequesterResolution(connect_url=access.connect_url, bot_token=workspace.bot_token)

    requester = Requester(
        tenant_id=workspace.identity.tenant_id,
        slack_user_id=slack_user_id,
        email=email,
        github_user_id=access.github_user_id,
        github_email=access.github_email,
        github_installation_id=access.github_installation_id,
    )
    return SlackRequesterResolution(requester=requester, bot_token=workspace.bot_token)
