"""GitHub repository permissions via GraphQL → HAS_PERMISSION edges."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from common.permissions import PERMISSION_EFFECT_GRANT, PERMISSION_TYPES_BY_APP
from github import GithubException
from github.MainClass import Github
from github.Repository import Repository

from integrations.core.graph_writer import ConnectionRef, GroupRow, PermissionRow, merge_groups, merge_permissions
from integrations.github.ingestion.shared import GITHUB_APP, gql_string
from integrations.github.ingestion.users import ensure_identities_for_logins

logger = logging.getLogger(__name__)

DEFAULT_REPO_BATCH_SIZE = 25
_COLLABORATORS_FRAGMENT = """
    collaborators(first: 100) {
      edges {
        permission
        node {
          login
        }
      }
    }"""
_ORG_TEAMS_FRAGMENT = """
    teams(first: 100) {
      pageInfo {
        hasNextPage
      }
      edges {
        node {
          slug
          repositories(first: 100) {
            pageInfo {
              hasNextPage
            }
            edges {
              permission
              node {
                name
                owner {
                  login
                }
              }
            }
          }
        }
      }
    }"""


@dataclass(frozen=True)
class RepoPermissionGrant:
    """One subject's permission on a repository."""

    repo_full_name: str
    subject_kind: Literal["user", "team"]
    subject_key: str
    permission: str


def repo_alias(index: int) -> str:
    """Return a stable GraphQL alias for a repo block."""
    return f"repo{index}"


def build_repo_collaborators_graphql(repos: list[Repository]) -> str:
    """Build a multi-repo GraphQL query for direct collaborator access."""
    if not repos:
        return "query { __typename }"

    blocks: list[str] = []
    for index, repo in enumerate(repos):
        owner, name = repo.full_name.split("/", 1)
        alias = repo_alias(index)
        blocks.append(
            f"""
  {alias}: repository(owner: {gql_string(owner)}, name: {gql_string(name)}) {{
{_COLLABORATORS_FRAGMENT}
  }}"""
        )

    return f"query {{{''.join(blocks)}\n}}"


def build_org_team_permissions_graphql(org_login: str) -> str:
    """Build a GraphQL query for team → repository permissions via the org."""
    return f"""query {{
  organization(login: {gql_string(org_login)}) {{
{_ORG_TEAMS_FRAGMENT}
  }}
}}"""


def parse_repo_collaborator_permissions_response(
    repos: list[Repository],
    response: dict[str, object],
) -> list[RepoPermissionGrant]:
    """Parse collaborator permissions from a batched repository query."""
    data = response.get("data")
    if not isinstance(data, dict):
        logger.warning("permissions_graphql_missing_data")
        return []

    grants: list[RepoPermissionGrant] = []
    for index, repo in enumerate(repos):
        repo_data = data.get(repo_alias(index))
        if not isinstance(repo_data, dict):
            logger.warning("permissions_graphql_repo_missing full_name=%s", repo.full_name)
            continue

        grants.extend(_parse_collaborator_grants(repo.full_name, repo_data))

    return grants


def parse_org_team_permissions_response(
    *,
    org_login: str,
    target_repo_uris: set[str],
    response: dict[str, object],
) -> list[RepoPermissionGrant]:
    """Parse team permissions from an organization teams query."""
    data = response.get("data")
    if not isinstance(data, dict):
        logger.warning("permissions_graphql_missing_data")
        return []

    organization = data.get("organization")
    if not isinstance(organization, dict):
        logger.warning("permissions_graphql_org_missing org=%s", org_login)
        return []

    teams = organization.get("teams")
    if not isinstance(teams, dict):
        return []

    page_info = teams.get("pageInfo")
    if isinstance(page_info, dict) and page_info.get("hasNextPage") is True:
        logger.warning("permissions_graphql_teams_truncated org=%s", org_login)

    edges = teams.get("edges")
    if not isinstance(edges, list):
        return []

    grants: list[RepoPermissionGrant] = []
    for team_edge in edges:
        if not isinstance(team_edge, dict):
            continue
        team_node = team_edge.get("node")
        if not isinstance(team_node, dict):
            continue
        slug = team_node.get("slug")
        if not isinstance(slug, str):
            continue

        repositories = team_node.get("repositories")
        if not isinstance(repositories, dict):
            continue

        repo_page_info = repositories.get("pageInfo")
        if isinstance(repo_page_info, dict) and repo_page_info.get("hasNextPage") is True:
            logger.warning("permissions_graphql_team_repos_truncated org=%s team=%s", org_login, slug)

        repo_edges = repositories.get("edges")
        if not isinstance(repo_edges, list):
            continue

        for repo_edge in repo_edges:
            if not isinstance(repo_edge, dict):
                continue
            permission = repo_edge.get("permission")
            repo_node = repo_edge.get("node")
            if not isinstance(permission, str) or not isinstance(repo_node, dict):
                continue

            repo_name = repo_node.get("name")
            if not isinstance(repo_name, str):
                continue

            owner_login = org_login
            owner = repo_node.get("owner")
            if isinstance(owner, dict):
                owner_value = owner.get("login")
                if isinstance(owner_value, str):
                    owner_login = owner_value

            repo_full_name = f"{owner_login}/{repo_name}"
            if repo_full_name not in target_repo_uris:
                continue

            grants.append(
                RepoPermissionGrant(
                    repo_full_name=repo_full_name,
                    subject_kind="team",
                    subject_key=slug,
                    permission=permission,
                )
            )

    return grants


def fetch_repo_permissions(
    gh: Github,
    repos: list[Repository],
    *,
    org_login: str | None = None,
    batch_size: int = DEFAULT_REPO_BATCH_SIZE,
) -> list[RepoPermissionGrant]:
    """Fetch collaborator and team permissions for repositories via GraphQL."""
    grants: list[RepoPermissionGrant] = []
    target_repo_uris = {repo.full_name for repo in repos}

    for start in range(0, len(repos), batch_size):
        batch = repos[start : start + batch_size]
        query = build_repo_collaborators_graphql(batch)
        _headers, response = gh.requester.graphql_query(query, {})
        grants.extend(parse_repo_collaborator_permissions_response(batch, response))

    if org_login is not None:
        query = build_org_team_permissions_graphql(org_login)
        _headers, response = gh.requester.graphql_query(query, {})
        grants.extend(
            parse_org_team_permissions_response(
                org_login=org_login,
                target_repo_uris=target_repo_uris,
                response=response,
            )
        )

    return grants


async def ensure_team_external_ids(
    gh: Github,
    slugs: set[str],
    *,
    org_login: str,
    connection: ConnectionRef,
    known_external_ids: dict[str, str],
) -> dict[str, str]:
    external_ids = dict(known_external_ids)
    missing_slugs = sorted(slug for slug in slugs if slug not in external_ids)
    if not missing_slugs:
        return external_ids

    org = gh.get_organization(org_login)
    rows: list[GroupRow] = []
    for slug in missing_slugs:
        try:
            team = org.get_team_by_slug(slug)
        except GithubException:
            logger.warning("permissions_skip_unknown_team org=%s slug=%s", org_login, slug)
            continue
        external_ids[slug] = str(team.id)
        rows.append(
            GroupRow(
                external_id=str(team.id),
                name=team.slug,
                description=team.description or team.name,
                extra={},
                connection_app=connection["app"],
                connection_external_id=connection["external_id"],
            )
        )

    if rows:
        await merge_groups(rows)

    return external_ids


async def ingest_permissions(
    gh: Github,
    repos: list[Repository],
    resources_by_uri: dict[str, str],
    *,
    connection: ConnectionRef,
    org_login: str | None = None,
    groups_by_slug: dict[str, str] | None = None,
    identity_external_ids: dict[str, str] | None = None,
) -> None:
    """Write HAS_PERMISSION edges for repository access."""
    grants = fetch_repo_permissions(gh, repos, org_login=org_login)
    logger.info("permissions_fetched grants=%s repos=%s", len(grants), len(repos))

    user_logins = {grant.subject_key for grant in grants if grant.subject_kind == "user"}
    team_slugs = {grant.subject_key for grant in grants if grant.subject_kind == "team"}

    resolved_identities = await ensure_identities_for_logins(
        gh,
        user_logins,
        connection=connection,
        known_external_ids=identity_external_ids or {},
    )
    resolved_teams = dict(groups_by_slug or {})
    if org_login is not None and team_slugs:
        resolved_teams = await ensure_team_external_ids(
            gh,
            team_slugs,
            org_login=org_login,
            connection=connection,
            known_external_ids=resolved_teams,
        )

    edge_rows: list[PermissionRow] = []
    for grant in grants:
        if grant.permission not in PERMISSION_TYPES_BY_APP["github"]:
            logger.warning("permissions_unknown_value permission=%s repo=%s", grant.permission, grant.repo_full_name)
        resource_external_id = resources_by_uri.get(grant.repo_full_name)
        if resource_external_id is None:
            logger.warning("permissions_skip_unknown_repo full_name=%s", grant.repo_full_name)
            continue

        if grant.subject_kind == "user":
            subject_external_id = resolved_identities.get(grant.subject_key)
            if subject_external_id is None:
                logger.warning("permissions_skip_unknown_user login=%s", grant.subject_key)
                continue
        else:
            if org_login is None:
                logger.warning("permissions_skip_team_non_org team=%s", grant.subject_key)
                continue
            subject_external_id = resolved_teams.get(grant.subject_key)
            if subject_external_id is None:
                logger.warning("permissions_skip_unknown_team slug=%s", grant.subject_key)
                continue

        edge_rows.append(
            PermissionRow(
                subject_kind="identity" if grant.subject_kind == "user" else "group",
                subject_app=GITHUB_APP,
                subject_external_id=subject_external_id,
                target_kind="resource",
                target_external_id=resource_external_id,
                permission=grant.permission,
                effect=PERMISSION_EFFECT_GRANT,
                extra={},
            )
        )

    await merge_permissions(edge_rows)
    logger.info("permissions_merged edges=%s", len(edge_rows))


def _parse_collaborator_grants(repo_full_name: str, repo_data: dict[str, object]) -> list[RepoPermissionGrant]:
    collaborators = repo_data.get("collaborators")
    if not isinstance(collaborators, dict):
        return []

    edges = collaborators.get("edges")
    if not isinstance(edges, list):
        return []

    grants: list[RepoPermissionGrant] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        permission = edge.get("permission")
        node = edge.get("node")
        if not isinstance(permission, str) or not isinstance(node, dict):
            continue
        login = node.get("login")
        if not isinstance(login, str):
            continue
        grants.append(
            RepoPermissionGrant(
                repo_full_name=repo_full_name,
                subject_kind="user",
                subject_key=login,
                permission=permission,
            )
        )
    return grants
