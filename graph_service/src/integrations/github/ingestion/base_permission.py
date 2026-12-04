"""GitHub org base permission → an org-wide grant on every repository (AppConnection -> repository Scope).

Base permissions apply to all org members on any of the org's repositories, and not to outside collaborators
(those are external identities, which org-wide grants skip).
"""

from __future__ import annotations

import logging

from common.permissions import GITHUB_PERMISSION_ADMIN, GITHUB_PERMISSION_READ, GITHUB_PERMISSION_WRITE
from github.GithubException import GithubException
from github.MainClass import Github
from github.NamedUser import NamedUser
from github.Organization import Organization

from integrations.core.graph_writer import ConnectionRef, scope_external_id
from integrations.core.pipeline import OrgWideGrant
from integrations.github.ingestion.scopes import GITHUB_SCOPE_REPOSITORY

logger = logging.getLogger(__name__)

# REST default_repository_permission -> repository permission; "none" gives nothing.
PERMISSION_BY_BASE_PERMISSION = {
    "read": GITHUB_PERMISSION_READ,
    "write": GITHUB_PERMISSION_WRITE,
    "admin": GITHUB_PERMISSION_ADMIN,
}


def build_base_permission_grants(base_permission: str | None, *, connection: ConnectionRef) -> list[OrgWideGrant]:
    permission = PERMISSION_BY_BASE_PERMISSION.get(base_permission or "")
    if permission is None:
        return []
    return [
        OrgWideGrant(
            target_kind="scope",
            target_external_id=scope_external_id(connection, GITHUB_SCOPE_REPOSITORY),
            permission=permission,
            extra={"access_type": "all_records", "base_permission": base_permission},
        )
    ]


def fetch_base_permission_grants(
    gh: Github,
    account: Organization | NamedUser,
    *,
    connection: ConnectionRef,
) -> list[OrgWideGrant]:
    """The org's base repository permission. A user account has none."""
    if account.type != "Organization":
        return []
    try:
        base_permission = gh.get_organization(account.login).default_repository_permission
    except GithubException as exc:
        logger.warning("base_permission_fetch_failed login=%s error=%s", account.login, exc)
        return []
    if base_permission is None:
        logger.warning("base_permission_unavailable login=%s", account.login)
    logger.info("base_permission login=%s value=%s", account.login, base_permission)
    return build_base_permission_grants(base_permission, connection=connection)
