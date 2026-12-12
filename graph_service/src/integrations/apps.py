"""The apps with graph ingestion. A new app adds its ``AppIngestion`` subclass here and nowhere else."""

from __future__ import annotations

from integrations.core.pipeline import AppIngestion
from integrations.github.ingestion.app import GithubIngestion
from integrations.salesforce.ingestion.app import SalesforceIngestion

INGESTION_BY_APP: dict[str, type[AppIngestion]] = {
    ingestion.app: ingestion for ingestion in (GithubIngestion, SalesforceIngestion)
}
