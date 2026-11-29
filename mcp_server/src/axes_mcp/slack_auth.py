"""Sign in with Slack for MCP clients.

The MCP server is the OAuth authorization server Claude Code / Cursor talk to (dynamic
client registration, tokens). FastMCP's OAuthProxy hands the login step to Slack's
OpenID Connect, so the person behind an MCP token is a verified Slack user in a
verified workspace: the same identity the Slack bot trusts.
"""

from __future__ import annotations

import base64
import hashlib
import logging

import httpx
from cryptography.fernet import Fernet
from fastmcp.server.auth import TokenVerificationError, TokenVerifier
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.utilities.token_cache import TokenCache
from key_value.aio.stores.postgresql import PostgreSQLStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

from axes_mcp.config import mcp_settings

logger = logging.getLogger(__name__)

SLACK_AUTHORIZE_URL = "https://slack.com/openid/connect/authorize"
SLACK_TOKEN_URL = "https://slack.com/api/openid.connect.token"  # nosec B105 — an endpoint URL, not a secret
SLACK_USERINFO_URL = "https://slack.com/api/openid.connect.userInfo"
SLACK_SCOPES = ["openid", "email", "profile"]
SLACK_USER_ID_CLAIM = "https://slack.com/user_id"
SLACK_TEAM_ID_CLAIM = "https://slack.com/team_id"

# Redirect URIs MCP clients may register: Claude Code / CLI loopback, Cursor, Claude web.
ALLOWED_CLIENT_REDIRECT_URIS = [
    "http://localhost:*",
    "http://127.0.0.1:*",
    "cursor://*",
    "https://claude.ai/*",
    "https://claude.com/*",
]

_TOKEN_CACHE_SECONDS = 300
_CLIENT_REGISTRATION_TTL_SECONDS = 30 * 24 * 3600


class SlackTokenVerifier(TokenVerifier):
    """Verify a Slack OpenID access token through ``openid.connect.userInfo``.

    Slack user tokens are opaque, so the only check is asking Slack who the token
    belongs to. Results are cached briefly to stay under Slack's rate limits.
    """

    def __init__(self) -> None:
        super().__init__(required_scopes=SLACK_SCOPES)
        self._cache = TokenCache(ttl_seconds=_TOKEN_CACHE_SECONDS, max_size=10_000)

    async def verify_token(self, token: str) -> AccessToken | None:
        is_cached, cached = self._cache.get(token)
        if is_cached:
            return cached

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(SLACK_USERINFO_URL, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise TokenVerificationError("Slack token verification unavailable") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise TokenVerificationError(f"Slack token verification unavailable: HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            return None
        if not isinstance(data, dict) or not data.get("ok"):
            error = data.get("error") if isinstance(data, dict) else None
            if error == "ratelimited":
                raise TokenVerificationError("Slack token verification rate limited")
            logger.info("slack_token_rejected error=%s", error)
            return None

        slack_user_id = str(data.get(SLACK_USER_ID_CLAIM) or "").strip()
        team_id = str(data.get(SLACK_TEAM_ID_CLAIM) or "").strip()
        if not slack_user_id or not team_id:
            logger.info("slack_token_missing_identity has_user=%s has_team=%s", bool(slack_user_id), bool(team_id))
            return None

        email = str(data.get("email") or "").strip() if data.get("email_verified") else ""
        result = AccessToken(
            token=token,
            client_id=slack_user_id,
            scopes=list(SLACK_SCOPES),
            expires_at=None,
            subject=slack_user_id,
            claims={
                "sub": slack_user_id,
                "slack_user_id": slack_user_id,
                "slack_team_id": team_id,
                "email": email,
                "name": data.get("name"),
            },
        )
        self._cache.set(token, result)
        return result


def _storage_fernet(secret: str) -> Fernet:
    digest = hashlib.sha256(f"axes-mcp-oauth-store:{secret}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def build_slack_auth() -> OAuthProxy:
    """OAuth proxy that logs MCP clients in with Slack and keeps its state in Postgres."""
    storage = FernetEncryptionWrapper(
        key_value=PostgreSQLStore(url=mcp_settings.asyncpg_url, table_name=mcp_settings.OAUTH_STORE_TABLE),
        fernet=_storage_fernet(mcp_settings.MCP_JWT_SIGNING_KEY),
        raise_on_decryption_error=False,
    )
    return OAuthProxy(  # nosec B106 — token_endpoint_auth_method is a method name, not a secret
        upstream_authorization_endpoint=SLACK_AUTHORIZE_URL,
        upstream_token_endpoint=SLACK_TOKEN_URL,
        upstream_client_id=mcp_settings.SLACK_CLIENT_ID,
        upstream_client_secret=mcp_settings.SLACK_CLIENT_SECRET,
        token_verifier=SlackTokenVerifier(),
        base_url=mcp_settings.public_url,
        issuer_url=mcp_settings.public_url,
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URIS,
        # Slack's OpenID endpoints take neither PKCE nor RFC 8707 resource indicators.
        forward_pkce=False,
        forward_resource=False,
        token_endpoint_auth_method="client_secret_post",
        client_storage=storage,
        jwt_signing_key=mcp_settings.MCP_JWT_SIGNING_KEY,
        client_registration_ttl_seconds=_CLIENT_REGISTRATION_TTL_SECONDS,
    )
