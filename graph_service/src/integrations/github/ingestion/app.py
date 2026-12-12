"""GitHub installation ingestion: the GitHub implementation of each access pattern.

The pipeline in ``integrations.core.pipeline`` runs the steps and writes the graph; this class only reads the
installation and maps it to rows.
"""

from __future__ import annotations

from typing import Any, Self

from github.Installation import Installation
from github.MainClass import Github
from github.NamedUser import NamedUser
from github.Organization import Organization
from github.Repository import Repository

from integrations.core.graph_writer import (
    AppConnectionRow,
    AppIdentityRow,
    GroupRow,
    MemberOfRow,
    ResourceRow,
    ScopeRow,
)
from integrations.core.pipeline import AppIngestion, IngestionContext, OrgWideGrant, ResourceAccess, config_str
from integrations.github.ingestion.base_permission import fetch_base_permission_grants
from integrations.github.ingestion.org import connection_row_from_account
from integrations.github.ingestion.permissions import fetch_repo_access
from integrations.github.ingestion.repos import resource_row_from_github
from integrations.github.ingestion.scopes import scope_rows_for_connection
from integrations.github.ingestion.shared import GITHUB_APP, make_github_integration
from integrations.github.ingestion.teams import (
    TeamRecord,
    build_identity_member_of_rows,
    build_subteam_member_of_rows,
    fetch_team_records,
    group_row_from_record,
)
from integrations.github.ingestion.users import fetch_account_members, fetch_users, identity_row_from_github


class GithubIngestion(AppIngestion):
    app = GITHUB_APP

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
        self.identity_ids_by_login: dict[str, str] = {}
        self.teams: list[TeamRecord] = []
        self.repos: list[Repository] = []

    @property
    def org_login(self) -> str | None:
        return self.account.login if self.account.type == "Organization" else None

    async def connection(self, ctx: IngestionContext) -> AppConnectionRow:
        return connection_row_from_account(self.account)

    async def identities(self, ctx: IngestionContext) -> list[AppIdentityRow]:
        """Org members, plus team members that are not (read with the teams, so they exist before memberships)."""
        users = fetch_account_members(self.gh, self.account)
        self.teams = fetch_team_records(self.gh, self.account)
        team_logins = {login for team in self.teams for login in team.member_logins}
        users += fetch_users(self.gh, team_logins, known_logins={user.login for user in users})
        self.identity_ids_by_login = {user.login: str(user.id) for user in users}
        return [identity_row_from_github(user, connection=ctx.connection) for user in users]

    async def groups(self, ctx: IngestionContext) -> list[GroupRow]:
        return [group_row_from_record(team, connection=ctx.connection) for team in self.teams]

    async def scopes(self, ctx: IngestionContext) -> list[ScopeRow]:
        return scope_rows_for_connection(ctx.connection)

    async def resources(self, ctx: IngestionContext) -> list[ResourceRow]:
        self.repos = list(self.installation.get_repos())
        return [resource_row_from_github(repo, connection=ctx.connection) for repo in self.repos]

    async def memberships(self, ctx: IngestionContext) -> list[MemberOfRow]:
        """Team members and child teams."""
        return build_subteam_member_of_rows(self.teams) + build_identity_member_of_rows(
            self.teams,
            identity_external_ids=self.identity_ids_by_login,
            member_app=GITHUB_APP,
        )

    async def org_wide_grants(self, ctx: IngestionContext) -> list[OrgWideGrant]:
        """The org's base permission: what every member has on every repository."""
        return fetch_base_permission_grants(self.gh, self.account, connection=ctx.connection)

    async def resource_access(self, ctx: IngestionContext) -> ResourceAccess:
        """Collaborators and teams on each repository."""
        return fetch_repo_access(
            self.gh,
            self.repos,
            {repo.full_name: str(repo.id) for repo in self.repos},
            connection=ctx.connection,
            org_login=self.org_login,
            identity_ids_by_login=self.identity_ids_by_login,
            team_ids_by_slug={team.slug: str(team.team_id) for team in self.teams},
        )
