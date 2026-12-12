"""Each real app ingestion, run through the whole pipeline against fake API data and a recorded graph."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from integrations.core.pipeline import run_ingestion
from integrations.github.ingestion.app import GithubIngestion
from integrations.salesforce.ingestion import record_access
from integrations.salesforce.ingestion.app import SalesforceIngestion

ANN, BOB = "005000000000001AAA", "005000000000002AAA"
ROLE_TOP, ROLE_LOW = "00E000000000001AAA", "00E000000000002AAA"
QUEUE, EVERYONE = "00G000000000001AAA", "00G000000000002AAA"
TOP_GROUP, LOW_GROUP = "00G000000000003AAA", "00G000000000004AAA"
PROFILE, PERMISSION_SET = "00e000000000001AAA", "0PS000000000001AAA"
ACCOUNT, ACCOUNT_2 = "001000000000001AAA", "001000000000002AAA"


def _edges(calls: list[Any], edge: str, *fields: str) -> set[tuple[Any, ...]]:
    return {tuple(row[field] for field in fields) for query, rows in calls if f":{edge}" in query for row in rows}


GRANT = ("subject_kind", "subject_external_id", "target_external_id", "permission", "access_type")


def _github_user(user_id: int, login: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id, login=login, name=login, email=None, type="User", html_url="https://x", avatar_url=None
    )


class FakeGithub:
    def __init__(self) -> None:
        self.ann, self.eve = _github_user(1, "ann"), _github_user(2, "eve")
        team = SimpleNamespace(
            id=10, slug="core", name="Core", description="", parent=None, get_members=lambda: [self.ann]
        )
        self.org = SimpleNamespace(
            id=42,
            login="acme",
            type="Organization",
            html_url="https://x",
            avatar_url=None,
            default_repository_permission="read",
            get_members=lambda role="all": [self.ann],
            get_teams=lambda: [team],
        )
        self.requester = SimpleNamespace(graphql_query=self._graphql)

    def get_organization(self, _login: str) -> SimpleNamespace:
        return self.org

    def get_user(self, login: str) -> SimpleNamespace:
        return {"ann": self.ann, "eve": self.eve}[login]

    def _graphql(self, query: str, _variables: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if "collaborators" in query:
            assert "affiliation: DIRECT" in query
            if 'after: "page2"' in query:
                # Maintain on the repository, and more through a team.
                edges = [_collaborator("eve", "ADMIN", Repository="maintain", Team="admin")]
                return {}, {"data": {"repo0": {"collaborators": {"edges": edges, "pageInfo": {"hasNextPage": False}}}}}
            # Nothing on the repository itself: ann has it as an org owner.
            edges = [_collaborator("ann", "ADMIN", Organization="admin")]
            page_info = {"hasNextPage": True, "endCursor": "page2"}
            return {}, {"data": {"repo0": {"collaborators": {"edges": edges, "pageInfo": page_info}}}}
        repos = {"edges": [_edge("ADMIN", name="axes", owner={"login": "acme"})]}
        return {}, {"data": {"organization": {"teams": {"edges": [{"node": {"slug": "core", "repositories": repos}}]}}}}


def _edge(permission: str, **node: Any) -> dict[str, Any]:
    return {"permission": permission, "node": node}


def _collaborator(login: str, permission: str, **role_by_source: str) -> dict[str, Any]:
    sources = [
        {"permission": "WRITE", "roleName": role, "source": {"__typename": source}}
        for source, role in role_by_source.items()
    ]
    return {"permission": permission, "node": {"login": login}, "permissionSources": sources}


@pytest.mark.unit
async def test_github_ingestion(graph_calls: list[Any]) -> None:
    gh = FakeGithub()
    repo = SimpleNamespace(id=99, name="axes", full_name="acme/axes")
    installation = SimpleNamespace(account=gh.org, get_repos=lambda: [repo])

    await run_ingestion(GithubIngestion(gh, installation), tenant_id="t", tenant_name="T")  # type: ignore[arg-type]

    assert _edges(graph_calls, "MEMBER_OF", "member_external_id", "container_external_id") == {("1", "10")}
    assert _edges(graph_calls, "HAS_PERMISSION", *GRANT) == {
        ("connection", "42", "github:42:repository", "READ", "all_records"),
        ("profile", "42:owner", "github:42:repository", "ADMIN", "all_records"),
        ("identity", "2", "99", "MAINTAIN", "record"),
        ("group", "10", "99", "ADMIN", "record"),
    }
    assert _edges(graph_calls, "ASSIGNED_PROFILE", "subject_external_id", "profile_external_id") == {("1", "42:owner")}
    identities = {
        row["external_id"]: row["external"]
        for query, rows in graph_calls
        if "MERGE (n:AppIdentity" in query
        for row in rows
    }
    assert identities == {"1": False, "2": True}


def _field(name: str, **properties: Any) -> dict[str, Any]:
    return {"name": name, "label": name, "type": "string", **properties}


class FakeSalesforce:
    """Answers each SOQL query by its FROM object, and describes the objects below."""

    sf_instance = "acme.my.salesforce.com"
    _fields = {
        "Account": [_field("Id"), _field("Name", nameField=True), _field("OwnerId")],
        "AccountShare": [
            _field(name)
            for name in ("Id", "AccountId", "UserOrGroupId", "RowCause", "AccountAccessLevel", "ContactAccessLevel")
        ],
        "PermissionSet": [_field("PermissionsApiEnabled", type="boolean")],
        "User": [],
    }

    def __init__(self) -> None:
        share = {"RowCause": "Manual", "AccountAccessLevel": "Edit", "ContactAccessLevel": "Read"}
        self.rows: dict[str, list[dict[str, Any]]] = {
            "Organization": [{"Id": "00Daaa", "Name": "Acme"}],
            "User": [
                {
                    "Id": ANN,
                    "Name": "Ann",
                    "Email": "Ann@acme.com",
                    "UserType": "Standard",
                    "UserRoleId": ROLE_TOP,
                    "ProfileId": PROFILE,
                },
                {
                    "Id": BOB,
                    "Name": "Bob",
                    "Email": "bob@acme.com",
                    "UserType": "Standard",
                    "UserRoleId": ROLE_LOW,
                    "ProfileId": PROFILE,
                },
            ],
            "UserRole": [
                {"Id": ROLE_TOP, "Name": "Top", "ParentRoleId": None},
                {"Id": ROLE_LOW, "Name": "Low", "ParentRoleId": ROLE_TOP},
            ],
            "Group": [
                {"Id": QUEUE, "Name": "Queue", "Type": "Queue", "DoesIncludeBosses": False},
                {"Id": TOP_GROUP, "Name": "Top", "Type": "Role", "RelatedId": ROLE_TOP, "DoesIncludeBosses": True},
                {"Id": LOW_GROUP, "Name": "Low", "Type": "Role", "RelatedId": ROLE_LOW, "DoesIncludeBosses": True},
            ],
            "GroupMember": [{"Id": "x", "GroupId": QUEUE, "UserOrGroupId": BOB}],
            "Profile": [{"Id": PROFILE, "Name": "Standard"}],
            "PermissionSet": [{"Id": PERMISSION_SET, "Name": "Api", "PermissionsApiEnabled": True}],
            "PermissionSetAssignment": [{"AssigneeId": BOB, "PermissionSetId": PERMISSION_SET}],
            "ObjectPermissions": [{"ParentId": PERMISSION_SET, "SobjectType": "Account", "PermissionsRead": True}],
            "FieldPermissions": [
                {"ParentId": PERMISSION_SET, "SobjectType": "Account", "Field": "Account.Name", "PermissionsEdit": True}
            ],
            "EntityDefinition": [{"QualifiedApiName": "Account", "InternalSharingModel": "Read"}],
            "AccountShare": [
                {"Id": "s1", "AccountId": ACCOUNT, "UserOrGroupId": BOB, **share},
                {"Id": "s2", "AccountId": ACCOUNT_2, "UserOrGroupId": EVERYONE, **share},
            ],
            "Account": [{"Id": ACCOUNT, "Name": "Big"}, {"Id": ACCOUNT_2, "Name": "Small"}],
            "SetupEntityAccess": [
                {"ParentId": PERMISSION_SET, "SetupEntityId": "01p000000000001AAA", "SetupEntityType": "ApexClass"}
            ],
        }

    def __getattr__(self, sobject: str) -> SimpleNamespace:
        return SimpleNamespace(describe=lambda: {"fields": self._fields.get(sobject, [])})

    def describe(self) -> dict[str, Any]:
        return {"sobjects": [{"name": name, "queryable": True} for name in ("Account", "AccountShare")]}

    def query(self, soql: str) -> dict[str, Any]:
        if "Type = 'Organization'" in soql:
            rows = [{"Id": EVERYONE}]
        elif "IsOwnedByProfile = true" in soql:
            rows = []  # no hidden permission sets
        else:
            match = re.search(r"\bFROM (\w+)", soql)
            rows = self.rows.get(match.group(1), []) if match else []
        return {"records": rows, "done": True}

    def toolingexecute(self, _path: str) -> dict[str, Any]:
        return {"records": []}


@pytest.mark.unit
async def test_salesforce_ingestion(graph_calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    settings = SimpleNamespace(share_object_allowlist=frozenset())
    monkeypatch.setattr(record_access, "get_salesforce_settings", lambda: settings)

    await run_ingestion(SalesforceIngestion(FakeSalesforce(), org_id="00Daaa"), tenant_id="t", tenant_name="T")  # type: ignore[arg-type]

    account = "salesforce:00Daaa:Account"
    assert _edges(graph_calls, "HAS_PERMISSION", *GRANT) == {
        ("profile", PERMISSION_SET, account, "read", "object"),
        ("profile", PERMISSION_SET, account, "edit", "field"),
        ("profile", PERMISSION_SET, "salesforce:00Daaa:permission:ApiEnabled", "enabled", "system"),
        ("profile", PERMISSION_SET, "salesforce:00Daaa:setup:ApexClass:01p000000000001AAA", "enabled", "setup"),
        ("connection", "00Daaa", account, "read", "all_records"),
        ("identity", BOB, ACCOUNT, "edit", "record"),
        ("identity", BOB, ACCOUNT, "read", "related_records"),
        ("connection", "00Daaa", ACCOUNT_2, "edit", "record"),  # shared with All Internal Users
        ("connection", "00Daaa", ACCOUNT_2, "read", "related_records"),
    }
    # Ann manages Bob through their roles; her access to his records is not copied to her.
    lines = _edges(graph_calls, "MANAGER_OF", "manager_group_external_id", "report_group_external_id")
    assert lines == {(TOP_GROUP, LOW_GROUP)}
    assert _edges(graph_calls, "MEMBER_OF", "member_external_id", "container_external_id") == {
        (BOB, QUEUE),
        (ANN, TOP_GROUP),
        (BOB, LOW_GROUP),
    }
    inherit = {
        row["external_id"]: json.loads(row["extra"])["managers_inherit"]
        for query, rows in graph_calls
        if "MERGE (n:Group" in query
        for row in rows
    }
    assert inherit == {QUEUE: False, TOP_GROUP: True, LOW_GROUP: True}
    assert _edges(graph_calls, "HAS_PROFILE", "external_id", "email") == {(ANN, "ann@acme.com"), (BOB, "bob@acme.com")}
