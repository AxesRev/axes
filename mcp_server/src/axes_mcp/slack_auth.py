"""Sign in with Slack for MCP clients.

FastMCP's OAuthProxy is the OAuth server Claude Code / Cursor talk to (client
registration, consent, tokens) and hands the login itself to Slack's OpenID Connect.
The person behind an MCP token is therefore a verified Slack user in a verified
workspace: the same identity the Slack bot trusts.
"""

from __future__ import annotations

import httpx
from cryptography.fernet import Fernet
from fastmcp.server.auth import TokenVerificationError, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.utilities.token_cache import TokenCache
from key_value.aio.stores.postgresql import PostgreSQLStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from pydantic import BaseModel, Field

from axes_mcp.config import mcp_settings

SLACK_SCOPES = ["openid", "email", "profile"]

# Redirect URIs MCP clients may register: Claude Code loopback, Cursor, Claude web.
_ALLOWED_CLIENT_REDIRECT_URIS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
    "cursor://*",
    "https://claude.ai/*",
    "https://claude.com/*",
]


class SlackUser(BaseModel):
    """The ``openid.connect.userInfo`` fields Axes uses."""

    user_id: str = Field(alias="https://slack.com/user_id")
    team_id: str = Field(alias="https://slack.com/team_id")
    email: str


class SlackTokenVerifier(TokenVerifier):
    """Verify a Slack user token by asking ``openid.connect.userInfo`` whose it is.

    Slack user tokens are opaque. Results are cached for five minutes to stay well
    under Slack's rate limits, since every MCP request is verified.
    """

    def __init__(self) -> None:
        super().__init__(required_scopes=SLACK_SCOPES)
        self._http = httpx.AsyncClient(timeout=10)
        self._cache = TokenCache(ttl_seconds=300, max_size=10_000)

    async def verify_token(self, token: str) -> AccessToken | None:
        is_cached, cached = self._cache.get(token)
        if is_cached:
            return cached

        try:
            response = await self._http.post(
                "https://slack.com/api/openid.connect.userInfo", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.TransportError as exc:
            raise TokenVerificationError("Slack is unreachable") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise TokenVerificationError(f"Slack token verification unavailable: HTTP {response.status_code}")
        payload = response.json()
        if not payload["ok"]:
            return None

        user = SlackUser.model_validate(payload)
        access_token = AccessToken(
            token=token,
            client_id=user.user_id,
            scopes=SLACK_SCOPES,
            subject=user.user_id,
            claims={"slack_user_id": user.user_id, "slack_team_id": user.team_id, "email": user.email},
        )
        self._cache.set(token, access_token)
        return access_token


def build_slack_auth() -> OAuthProxy:
    """OAuth proxy that logs MCP clients in with Slack and keeps its state encrypted in Postgres."""
    storage_key = derive_jwt_key(high_entropy_material=mcp_settings.MCP_JWT_SIGNING_KEY, salt="axes-mcp-oauth-store")
    return OAuthProxy(  # nosec B106 — upstream_token_endpoint is a URL, not a secret
        upstream_authorization_endpoint="https://slack.com/openid/connect/authorize",
        upstream_token_endpoint="https://slack.com/api/openid.connect.token",
        upstream_client_id=mcp_settings.SLACK_CLIENT_ID,
        upstream_client_secret=mcp_settings.SLACK_CLIENT_SECRET,
        token_verifier=SlackTokenVerifier(),
        base_url=mcp_settings.SERVER_URL,
        allowed_client_redirect_uris=_ALLOWED_CLIENT_REDIRECT_URIS,
        # Slack documents no RFC 8707 `resource` parameter on its OpenID endpoints.
        forward_resource=False,
        client_storage=FernetEncryptionWrapper(
            key_value=PostgreSQLStore(url=mcp_settings.asyncpg_url, table_name="mcp_oauth_store"),
            fernet=Fernet(storage_key),
        ),
        jwt_signing_key=mcp_settings.MCP_JWT_SIGNING_KEY,
        client_registration_ttl_seconds=30 * 24 * 3600,
    )
