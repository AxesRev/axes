"""GitHub org/account workspace ingestion (AppConnection)."""

from __future__ import annotations

import logging

from github.NamedUser import NamedUser
from github.Organization import Organization

from integrations.core.graph_writer import AppConnectionRow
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
        external_id=str(account.id),
        extra=extra.model_dump(),
    )
