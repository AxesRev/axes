"""GitHub repository ingestion (Resource nodes)."""

from __future__ import annotations

import logging

from github.Repository import Repository

from integrations.core.graph_writer import ConnectionRef, ResourceRow, scope_external_id
from integrations.github.ingestion.scopes import GITHUB_SCOPE_REPOSITORY

logger = logging.getLogger(__name__)


def resource_row_from_github(repo: Repository, *, connection: ConnectionRef) -> ResourceRow:
    return ResourceRow(
        external_id=str(repo.id),
        name=repo.name,
        uri=repo.full_name,
        kind=GITHUB_SCOPE_REPOSITORY,
        scope_external_id=scope_external_id(connection, GITHUB_SCOPE_REPOSITORY),
        connection_app=connection["app"],
        connection_external_id=connection["external_id"],
    )
