"""GitHub repository permissions via GraphQL → HAS_PERMISSION edges."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from common.permissions import ACCESS_RECORD, PERMISSION_EFFECT_GRANT, PERMISSION_TYPES_BY_APP
from github import GithubException
from github.MainClass import Github
from github.Repository import Repository

from integrations.core.graph_writer import GroupRow, PermissionRow
from integrations.core.pipeline import ResourceAccess
from integrations.github.ingestion.shared import gql_string
from integrations.github.ingestion.users import fetch_users, identity_row_from_github

logger = logging.getLogger(__name__)

DEFAULT_REPO_BATCH_SIZE = 25
# Only people given access on the repository itself. What everyone has through the org (base permission, owners) is
# one org-level edge, and team access is on the team, so copying either to each person would store members x repos.
_COLLABORATORS_FRAGMENT = """
    collaborators(first: 100, affiliation: %(affiliation)s, after: %(after)s) {
      pageInfo {
        hasNextPage
        endCursor
      }
      edges {
        permission
        node {
          login
        }
        permissionSources {
          permission
          roleName
          source {
            __typename
          }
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


@dataclass(frozen=True)
class CollaboratorPage:
    """One page of a repository's collaborators to read; ``after`` is None for the first."""

    repo: Repository
    after: str | None = None


def build_repo_collaborators_graphql(pages: list[CollaboratorPage], *, affiliation: str) -> str:
    """Build a multi-repo GraphQL query for collaborator access."""
    if not pages:
        return "query { __typename }"

    blocks: list[str] = []
    for index, page in enumerate(pages):
        owner, name = page.repo.full_name.split("/", 1)
        fragment = _COLLABORATORS_FRAGMENT % {
            "affiliation": affiliation,
            "after": gql_string(page.after) if page.after else "null",
        }
        blocks.append(
            f"""
  {repo_alias(index)}: repository(owner: {gql_string(owner)}, name: {gql_string(name)}) {{
{fragment}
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
    pages: list[CollaboratorPage],
    response: dict[str, object],
) -> tuple[list[RepoPermissionGrant], list[CollaboratorPage]]:
    """Grants in a batched collaborators response, and the pages still to read."""
    data = response.get("data")
    if not isinstance(data, dict):
        logger.warning("permissions_graphql_missing_data")
        return [], []

    grants: list[RepoPermissionGrant] = []
    next_pages: list[CollaboratorPage] = []
    for index, page in enumerate(pages):
        repo_data = data.get(repo_alias(index))
        if not isinstance(repo_data, dict):
            logger.warning("permissions_graphql_repo_missing full_name=%s", page.repo.full_name)
            continue

        grants.extend(_parse_collaborator_grants(page.repo.full_name, repo_data))
        page_info = (repo_data.get("collaborators") or {}).get("pageInfo") or {}
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            next_pages.append(CollaboratorPage(page.repo, after=page_info["endCursor"]))

    return grants, next_pages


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
    """Fetch direct collaborator and team permissions for repositories via GraphQL."""
    grants: list[RepoPermissionGrant] = []
    target_repo_uris = {repo.full_name for repo in repos}

    # DIRECT is defined for an organization's repositories; a user's repositories have no org or teams to leave out.
    affiliation = "DIRECT" if org_login is not None else "ALL"
    pages = [CollaboratorPage(repo) for repo in repos]
    while pages:
        batch, pages = pages[:batch_size], pages[batch_size:]
        _headers, response = gh.requester.graphql_query(
            build_repo_collaborators_graphql(batch, affiliation=affiliation), {}
        )
        batch_grants, next_pages = parse_repo_collaborator_permissions_response(batch, response)
        grants.extend(batch_grants)
        pages.extend(next_pages)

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


def fetch_repo_access(
    gh: Github,
    repos: list[Repository],
    resources_by_uri: dict[str, str],
    *,
    org_login: str | None,
    identity_ids_by_login: dict[str, str],
    team_ids_by_slug: dict[str, str],
) -> ResourceAccess:
    """Collaborator and team grants on every repository, and users or teams first seen in them."""
    grants = fetch_repo_permissions(gh, repos, org_login=org_login)
    logger.info("permissions_fetched grants=%s repos=%s", len(grants), len(repos))

    user_logins = {grant.subject_key for grant in grants if grant.subject_kind == "user"}
    new_users = fetch_users(gh, user_logins, known_logins=set(identity_ids_by_login))
    identity_ids = {**identity_ids_by_login, **{user.login: str(user.id) for user in new_users}}

    team_ids = dict(team_ids_by_slug)
    new_groups: list[GroupRow] = []
    team_slugs = {grant.subject_key for grant in grants if grant.subject_kind == "team"}
    if org_login is not None:
        org = gh.get_organization(org_login)
        for slug in sorted(team_slugs - set(team_ids)):
            try:
                team = org.get_team_by_slug(slug)
            except GithubException:
                logger.warning("permissions_skip_unknown_team org=%s slug=%s", org_login, slug)
                continue
            team_ids[slug] = str(team.id)
            new_groups.append(
                GroupRow(
                    external_id=str(team.id),
                    name=team.slug,
                    description=team.description or team.name,
                    attach_label="add to team",
                    extra={},
                )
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
            subject_external_id = identity_ids.get(grant.subject_key)
            if subject_external_id is None:
                logger.warning("permissions_skip_unknown_user login=%s", grant.subject_key)
                continue
        else:
            if org_login is None:
                logger.warning("permissions_skip_team_non_org team=%s", grant.subject_key)
                continue
            subject_external_id = team_ids.get(grant.subject_key)
            if subject_external_id is None:
                logger.warning("permissions_skip_unknown_team slug=%s", grant.subject_key)
                continue

        edge_rows.append(
            PermissionRow(
                subject_kind="identity" if grant.subject_kind == "user" else "group",
                subject_external_id=subject_external_id,
                target_kind="resource",
                target_external_id=resource_external_id,
                permission=grant.permission,
                access_type=ACCESS_RECORD,
                effect=PERMISSION_EFFECT_GRANT,
                extra={},
            )
        )

    return ResourceAccess(
        grants=edge_rows,
        # Not an org member or team member, so an outside collaborator.
        identities=[identity_row_from_github(user, external=True) for user in new_users],
        groups=new_groups,
    )


def _direct_permission(edge: dict[str, object]) -> str | None:
    """The permission given on the repository itself, or None when all of it comes from the org or a team.

    ``edge.permission`` is the highest of every source, so it is used only when GitHub lists no sources.
    """
    sources = edge.get("permissionSources")
    if not isinstance(sources, list) or not sources:
        permission = edge.get("permission")
        return permission if isinstance(permission, str) else None
    for source in sources:
        if source["source"]["__typename"] == "Repository":
            # source.permission has no triage or maintain, the role name does; a custom role keeps its base permission.
            role = str(source.get("roleName") or "").upper()
            return role if role in PERMISSION_TYPES_BY_APP["github"] else str(source["permission"])
    return None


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
        permission = _direct_permission(edge)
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
