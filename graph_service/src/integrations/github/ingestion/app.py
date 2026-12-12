"""GitHub installation ingestion: the GitHub implementation of each access pattern.

The pipeline in ``integrations.core.pipeline`` runs the steps and writes the graph; this class only reads the
installation and maps it to rows.
"""

from __future__ import annotations

from functools import cached_property
from typing import Any, Self

from github.Installation import Installation
from github.MainClass import Github
from github.NamedUser import NamedUser
from github.Organization import Organization
from github.Repository import Repository

from integrations.core.graph_writer import (
    AppConnectionRow,
    AppIdentityRow,
    AssignedProfileRow,
    GroupRow,
    MemberOfRow,
    PermissionRow,
    ProfileRow,
    ResourceRow,
    ScopeRow,
)
from integrations.core.pipeline import AppIngestion, IngestionContext, OrgWideGrant, ResourceAccess, config_str
from integrations.github.ingestion.base_permission import fetch_base_permission_grants
from integrations.github.ingestion.org import connection_row_from_account
from integrations.github.ingestion.owners import fetch_owner_assignments, owner_grant, owner_profile_row
from integrations.github.ingestion.permissions import fetch_repo_access
from integrations.github.ingestion.repos import resource_row_from_github
from integrations.github.ingestion.scopes import scope_rows_for_connection
from integrations.github.ingestion.shared import make_github_integration
from integrations.github.ingestion.teams import (
    TeamRecord,
    build_identity_member_of_rows,
    build_subteam_member_of_rows,
    fetch_team_records,
    group_row_from_record,
)
from integrations.github.ingestion.users import fetch_account_members, fetch_users, identity_row_from_github


class GithubIngestion(AppIngestion):
    app = "github"

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> Self | None:
        installation_id = config_str(config, "installation_id")
        if installation_id is None:
            return None
        integration = make_github_integration()
        return cls(
            integration.get_github_for_installation(int(installation_id)),
            integration.get_app_installation(int(installation_id)),
        )

    def __init__(self, gh: Github, installation: Installation) -> None:
        self.gh = gh
        self.installation = installation
        self.account: Organization | NamedUser = installation.account

    @property
    def org_login(self) -> str | None:
        return self.account.login if self.account.type == "Organization" else None

    @cached_property
    def teams(self) -> list[TeamRecord]:
        return fetch_team_records(self.gh, self.account)

    @cached_property
    def users(self) -> list[NamedUser]:
        """Org members, plus team members that are not."""
        members = fetch_account_members(self.gh, self.account)
        team_logins = {login for team in self.teams for login in team.member_logins}
        return members + fetch_users(self.gh, team_logins, known_logins={user.login for user in members})

    @cached_property
    def identity_ids_by_login(self) -> dict[str, str]:
        return {user.login: str(user.id) for user in self.users}

    @cached_property
    def repos(self) -> list[Repository]:
        return list(self.installation.get_repos())

    async def connection(self) -> AppConnectionRow:
        return connection_row_from_account(self.account)

    async def identities(self, ctx: IngestionContext) -> list[AppIdentityRow]:
        return [identity_row_from_github(user) for user in self.users]

    async def groups(self, ctx: IngestionContext) -> list[GroupRow]:
        return [group_row_from_record(team) for team in self.teams]

    async def profiles(self, ctx: IngestionContext) -> list[ProfileRow]:
        """The organization owner role. A user account has none."""
        return [owner_profile_row(ctx.connection)] if self.org_login else []

    async def scopes(self, ctx: IngestionContext) -> list[ScopeRow]:
        return scope_rows_for_connection(ctx.connection)

    async def resources(self, ctx: IngestionContext) -> list[ResourceRow]:
        return [resource_row_from_github(repo, connection=ctx.connection) for repo in self.repos]

    async def memberships(self, ctx: IngestionContext) -> list[MemberOfRow]:
        """Team members and child teams."""
        return build_subteam_member_of_rows(self.teams) + build_identity_member_of_rows(
            self.teams,
            identity_external_ids=self.identity_ids_by_login,
        )

    async def profile_assignments(self, ctx: IngestionContext) -> list[AssignedProfileRow]:
        if not self.org_login:
            return []
        return fetch_owner_assignments(self.gh, self.account, connection=ctx.connection)

    async def profile_grants(self, ctx: IngestionContext) -> list[PermissionRow]:
        return [owner_grant(ctx.connection)] if self.org_login else []

    async def org_wide_grants(self, ctx: IngestionContext) -> list[OrgWideGrant]:
        """The org's base permission: what every member has on every repository."""
        return fetch_base_permission_grants(self.gh, self.account, connection=ctx.connection)

    async def resource_access(self, ctx: IngestionContext) -> ResourceAccess:
        """People given access on a repository itself, and teams."""
        return fetch_repo_access(
            self.gh,
            self.repos,
            {repo.full_name: str(repo.id) for repo in self.repos},
            org_login=self.org_login,
            identity_ids_by_login=self.identity_ids_by_login,
            team_ids_by_slug={team.slug: str(team.team_id) for team in self.teams},
        )
