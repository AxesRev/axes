"""GitHub org/account workspace ingestion (AppConnection)."""

from __future__ import annotations

import logging

from github.NamedUser import NamedUser
from github.Organization import Organization

from integrations.core.graph_writer import AppConnectionRow
from integrations.github.ingestion.shared import GITHUB_APP
from integrations.github.models import GithubConnectionExtra

logger = logging.getLogger(__name__)


def connection_row_from_account(account: Organization | NamedUser) -> AppConnectionRow:
    """The org or user account the app is installed on."""
    extra = GithubConnectionExtra(
        org_id=account.id,
        login=account.login,
        type=account.type,
        html_url=account.html_url,
        avatar_url=account.avatar_url,
    )
    return AppConnectionRow(
        app=GITHUB_APP,
        external_id=str(account.id),
        name=GITHUB_APP,
        extra=extra.model_dump(),
    )
