"""The generic pipeline, run with a small fake app against a recorded graph."""

from __future__ import annotations

from typing import Any, Self

import pytest

from integrations.apps import INGESTION_BY_APP
from integrations.core import graph_writer
from integrations.core.graph_writer import (
    AppConnectionRow,
    AppIdentityRow,
    ManagerOfRow,
    PermissionRow,
    ResourceRow,
    ScopeRow,
    scope_external_id,
)
from integrations.core.pipeline import (
    AppIngestion,
    IngestionContext,
    OrgWideGrant,
    Ownership,
    ResourceAccess,
    run_ingestion,
)


@pytest.fixture
def graph_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[dict[str, Any]]]]:
    """Every (query, rows) the writer sends, in order."""
    calls: list[tuple[str, list[dict[str, Any]]]] = []

    async def record(query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append((query, params["rows"]))
        return []

    monkeypatch.setattr(graph_writer, "graph_query", record)
    return calls


class FakeIngestion(AppIngestion):
    app = "fake"

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> Self | None:
        return cls() if config else None

    async def connection(self) -> AppConnectionRow:
        return AppConnectionRow(external_id="org", extra={})

    async def identities(self, ctx: IngestionContext) -> list[AppIdentityRow]:
        return [_identity("u1", email=" Ann@Example.com "), _identity("u2", email=None)]


class FullIngestion(FakeIngestion):
    """Uses the patterns the pipeline derives edges from."""

    async def scopes(self, ctx: IngestionContext) -> list[ScopeRow]:
        return [ScopeRow(external_id=scope_external_id(ctx.connection, "Doc"), name="Doc", kind="object")]

    async def reporting_lines(self, ctx: IngestionContext) -> list[ManagerOfRow]:
        return [ManagerOfRow(manager_external_id="u2", report_external_id="u1")]

    async def org_wide_grants(self, ctx: IngestionContext) -> list[OrgWideGrant]:
        return [OrgWideGrant("scope", scope_external_id(ctx.connection, "Doc"), "read", extra={})]

    async def resource_access(self, ctx: IngestionContext) -> ResourceAccess:
        doc = ResourceRow(
            external_id="d1",
            name="d1",
            uri="d1",
            kind="Doc",
            scope_external_id=scope_external_id(ctx.connection, "Doc"),
        )
        return ResourceAccess(resources=[doc], owners=[Ownership("identity", "u1", "d1", extra={})])

    def manager_visibility(self, grant: PermissionRow, *, resource_kind: str) -> dict[str, object] | None:
        return {"via": grant["subject_external_id"], "kind": resource_kind}


def _identity(external_id: str, *, email: str | None) -> AppIdentityRow:
    return AppIdentityRow(external_id=external_id, name=external_id, external=False, email=email, extra={})


@pytest.mark.unit
async def test_people_are_linked_after_their_accounts_are_written(graph_calls: list[Any]) -> None:
    await run_ingestion(FakeIngestion(), tenant_id="t", tenant_name="T")

    queries = [query for query, _rows in graph_calls]
    written = next(i for i, query in enumerate(queries) if "MERGE (n:AppIdentity" in query)
    linked = next(i for i, query in enumerate(queries) if "HAS_PROFILE" in query)
    assert written < linked
    assert [(row["external_id"], row["email"]) for row in graph_calls[linked][1]] == [("u1", "ann@example.com")]


def _grants(calls: list[Any]) -> list[tuple[str, ...]]:
    return [
        (
            row["subject_kind"],
            row["subject_external_id"],
            row["target_external_id"],
            row["permission"],
            row["access_type"],
        )
        for query, rows in calls
        if "HAS_PERMISSION" in query
        for row in rows
    ]


@pytest.mark.unit
async def test_pipeline_derives_org_wide_owner_and_manager_grants(graph_calls: list[Any]) -> None:
    await run_ingestion(FullIngestion(), tenant_id="t", tenant_name="T")

    assert _grants(graph_calls) == [
        ("connection", "org", "fake:org:Doc", "read", "all_records"),
        ("identity", "u1", "d1", "all", "record"),
        ("identity", "u2", "d1", "all", "record"),
    ]
    assert graph_calls[-1][1][-1]["extra"] == '{"via": "u1", "kind": "Doc"}'
    assert all(
        row["app"] == "fake" and row["connection_external_id"] == "org" for _q, rows in graph_calls for row in rows
    )


@pytest.mark.unit
async def test_resource_access_can_be_skipped(graph_calls: list[Any]) -> None:
    await run_ingestion(FullIngestion(), tenant_id="t", tenant_name="T", skip_resource_access=True)

    assert _grants(graph_calls) == [("connection", "org", "fake:org:Doc", "read", "all_records")]


@pytest.mark.unit
@pytest.mark.parametrize("app", sorted(INGESTION_BY_APP))
def test_registered_apps_skip_an_incomplete_config(app: str) -> None:
    ingestion = INGESTION_BY_APP[app]
    assert ingestion.app == app
    assert ingestion.from_config({}) is None
