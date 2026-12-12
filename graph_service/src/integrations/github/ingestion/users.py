"""GitHub user ingestion (AppIdentity nodes)."""

from __future__ import annotations

import logging

from github import GithubException
from github.MainClass import Github
from github.NamedUser import NamedUser
from github.Organization import Organization

from integrations.core.graph_writer import AppIdentityRow, ConnectionRef
from integrations.github.ingestion.shared import GITHUB_APP
from integrations.github.models import GithubIdentityExtra

logger = logging.getLogger(__name__)


def identity_row_from_github(user: NamedUser, *, connection: ConnectionRef, external: bool = False) -> AppIdentityRow:
    """``external``: an outside collaborator, not an org member."""
    extra = GithubIdentityExtra(
        login=user.login,
        name=user.name,
        email=user.email,
        type=user.type,
        html_url=user.html_url,
        avatar_url=user.avatar_url,
    )
    return AppIdentityRow(
        app=GITHUB_APP,
        external_id=str(user.id),
        name=user.login,
        external=external,
        email=None,  # GitHub accounts are not linked to people by email
        extra=extra.model_dump(),
        connection_app=connection["app"],
        connection_external_id=connection["external_id"],
    )


def fetch_users(gh: Github, logins: set[str], *, known_logins: set[str]) -> list[NamedUser]:
    """Users named by login (team members, collaborators) that are not ingested yet."""
    users: list[NamedUser] = []
    for login in sorted(logins - known_logins):
        try:
            users.append(gh.get_user(login))
        except GithubException:
            logger.warning("skip_unknown_user login=%s", login)
    return users


def fetch_account_members(gh: Github, account: Organization | NamedUser) -> list[NamedUser]:
    """Org members, or the user itself for a user account."""
    if account.type == "Organization":
        return list(gh.get_organization(account.login).get_members())
    return [gh.get_user(account.login)]
