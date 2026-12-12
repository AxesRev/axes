"""GitHub organization owners → one Profile with admin on every repository, assigned to each owner."""

from __future__ import annotations

from common.permissions import ACCESS_ALL_RECORDS, GITHUB_PERMISSION_ADMIN, PERMISSION_EFFECT_GRANT
from github.MainClass import Github
from github.NamedUser import NamedUser
from github.Organization import Organization

from integrations.core.graph_writer import (
    AssignedProfileRow,
    ConnectionRef,
    PermissionRow,
    ProfileRow,
    scope_external_id,
)
from integrations.github.ingestion.scopes import GITHUB_SCOPE_REPOSITORY


def owner_profile_id(connection: ConnectionRef) -> str:
    return f"{connection['external_id']}:owner"


def owner_profile_row(connection: ConnectionRef) -> ProfileRow:
    return ProfileRow(
        external_id=owner_profile_id(connection),
        name="Organization owner",
        description="Full control of the organization: admin on every repository, members, billing and settings",
        attach_label="change the user's organization role to",
        activation_required=False,
        extra={},
    )


def owner_grant(connection: ConnectionRef) -> PermissionRow:
    return PermissionRow(
        subject_kind="profile",
        subject_external_id=owner_profile_id(connection),
        target_kind="scope",
        target_external_id=scope_external_id(connection, GITHUB_SCOPE_REPOSITORY),
        permission=GITHUB_PERMISSION_ADMIN,
        access_type=ACCESS_ALL_RECORDS,
        effect=PERMISSION_EFFECT_GRANT,
        extra={},
    )


def fetch_owner_assignments(
    gh: Github, account: Organization | NamedUser, *, connection: ConnectionRef
) -> list[AssignedProfileRow]:
    return [
        AssignedProfileRow(
            subject_kind="identity",
            subject_external_id=str(owner.id),
            profile_external_id=owner_profile_id(connection),
            expiration_date=None,
        )
        for owner in gh.get_organization(account.login).get_members(role="admin")
    ]
