"""GitHub app constants and client helpers. Graph rows and writers live in ``integrations.core.graph_writer``."""

from __future__ import annotations

import json

from github import Auth, GithubIntegration

from integrations.github.settings import get_github_settings

GITHUB_APP = "github"


def make_github_integration() -> GithubIntegration:
    settings = get_github_settings()
    auth = Auth.AppAuth(settings.GITHUB_APP_ID, settings.private_key)
    return GithubIntegration(auth=auth)


def gql_string(value: str) -> str:
    return json.dumps(value)
