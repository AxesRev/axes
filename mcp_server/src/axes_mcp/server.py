"""MCP channel adapter: the Slack access-request agent, exposed as MCP tools.

It resolves the signed-in Slack user into a ``Requester`` and runs the same LangGraph
``agent`` the Slack bot runs; the replies come back as the tool result.

API Gateway cuts requests at 30 seconds, so a tool call waits at most ``_RUN_WAIT_SECONDS``
for the run. A longer run is reported as ``running`` and read later with
``get_access_request_status``.
"""

from __future__ import annotations

from typing import Annotated, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from langgraph_sdk import get_client
from langgraph_sdk.client import LangGraphClient
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from axes_mcp.config import mcp_settings
from axes_mcp.db import session_scope
from axes_mcp.slack_auth import build_slack_auth
from common.agent_runs import (
    TERMINAL_RUN_STATUSES,
    DetectedRequirement,
    create_thread_id,
    latest_replies,
    latest_run,
    outcome_from_replies,
    start_run,
    wait_for_run,
)
from common.slack_identity import GithubLinkRequired, resolve_slack_requester

_CHANNEL = "mcp"
_RUN_WAIT_SECONDS = 20.0


class AccessRequestResult(BaseModel):
    """Where an access request stands."""

    request_id: str | None = Field(
        description="Pass to get_access_request_status, or to request_access to follow up. None if nothing ran."
    )
    status: Literal[
        "running", "approved", "denied", "no_permission_detected", "unsupported_app", "action_required", "failed"
    ] = Field(
        description=(
            "running: still in progress, call get_access_request_status. "
            "approved: Axes decided to grant and ran the grant. "
            "denied: Axes decided not to grant. "
            "no_permission_detected: Axes could not tell which permission is needed; follow up with details. "
            "unsupported_app: the request is for an app Axes does not manage. "
            "action_required: the user must open the link in message first. "
            "failed: the run failed; try again."
        )
    )
    message: str = Field(description="What happened, to show the user.")
    requirements: list[DetectedRequirement] = Field(default=[], description="Permissions Axes detected.")
    justification: str = Field(default="", description="Why Axes granted or denied the request.")


mcp = FastMCP(
    name="Axes",
    instructions=(
        "Axes handles access requests for the user's company apps (for example GitHub and Salesforce). "
        "When the user, or a task you are doing for them, needs a permission they do not have, call "
        "request_access with a plain-language description: which app, which resource, what level of "
        "access, and why. Axes evaluates it against company policy and grants it when allowed. "
        "If the result is 'running', call get_access_request_status with the request_id until it is done. "
        "Never request access the user's task does not need."
    ),
    auth=build_slack_auth(),
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "healthy", "service": "axes_mcp"})


def _signed_in_claims() -> dict[str, str]:
    token = get_access_token()
    if token is None:
        raise ToolError("Sign in with Slack to use Axes.")
    return token.claims


def _langgraph(slack_user_id: str) -> LangGraphClient:
    return get_client(url=mcp_settings.LANGGRAPH_API_URL, headers={"X-Slack-User-ID": slack_user_id})


async def _owned_thread_id(client: LangGraphClient, request_id: str, slack_user_id: str) -> str:
    try:
        thread = await client.threads.get(request_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        raise ToolError(f"Unknown request_id {request_id!r}.") from exc
    metadata = thread["metadata"]
    if metadata is None or metadata.get("channel") != _CHANNEL or metadata.get("slack_user_id") != slack_user_id:
        raise ToolError(f"Unknown request_id {request_id!r}.")
    return thread["thread_id"]


async def _result(client: LangGraphClient, thread_id: str) -> AccessRequestResult:
    run = await latest_run(client, thread_id)
    if run is None:
        raise ToolError("This request never started; send it again.")
    if run["status"] not in TERMINAL_RUN_STATUSES:
        return AccessRequestResult(
            request_id=thread_id,
            status="running",
            message="Axes is still working on this request. Call get_access_request_status with this request_id.",
        )
    if run["status"] != "success":
        return AccessRequestResult(
            request_id=thread_id, status="failed", message=f"The request run ended with status {run['status']}."
        )

    outcome = outcome_from_replies(await latest_replies(client, thread_id))
    match outcome.decision:
        case "approved":
            message = f"Axes approved the request and ran the grant.\n\n{outcome.grant_result}"
        case "denied":
            message = f"Axes did not grant the request. {outcome.justification}"
        case "no_permission_detected":
            message = (
                "Axes could not tell which permission this request needs. Call request_access again with this "
                "request_id and say which app, resource and access level you need."
            )
        case "unsupported_app":
            message = "\n\n".join(outcome.replies)
        case "no_reply":
            return AccessRequestResult(request_id=thread_id, status="failed", message="Axes finished without a reply.")
    return AccessRequestResult(
        request_id=thread_id,
        status=outcome.decision,
        message=message,
        requirements=outcome.requirements,
        justification=outcome.justification,
    )


@mcp.tool(annotations=ToolAnnotations(title="Request access", read_only_hint=False, open_world_hint=True))
async def request_access(
    request: Annotated[
        str,
        Field(
            description=(
                "What access is needed, in plain language: the app, the resource (repository, object, record, …), "
                "the access level, and why. Example: 'I need push access to the acme/payments repository to fix "
                "the failing deploy script.'"
            )
        ),
    ],
    request_id: Annotated[
        str | None, Field(description="request_id of an earlier request, to follow up in the same conversation.")
    ] = None,
) -> AccessRequestResult:
    """Ask Axes for access to a company app on behalf of the signed-in user.

    Axes works out which permission the request needs, evaluates it against company policy, and grants it
    when allowed. It is the same agent employees use in Slack.
    """
    claims = _signed_in_claims()
    slack_user_id = claims["slack_user_id"]
    async with session_scope() as session:
        requester = await resolve_slack_requester(
            session,
            slack_user_id=slack_user_id,
            team_id=claims["slack_team_id"],
            email=claims["email"],
            integrations_public_url=mcp_settings.INTEGRATIONS_PUBLIC_URL,
        )
    if requester is None:
        raise ToolError("Your Slack workspace has not installed Axes.")
    if isinstance(requester, GithubLinkRequired):
        return AccessRequestResult(
            request_id=request_id,
            status="action_required",
            message=(
                "Before Axes can act on your behalf it needs your GitHub account. Open this link to connect it, "
                f"then send the request again: {requester.connect_url}"
            ),
        )

    client = _langgraph(slack_user_id)
    if request_id is None:
        thread_id = await create_thread_id(
            client, {"channel": _CHANNEL, "slack_user_id": slack_user_id, "tenant_id": requester.tenant_id}
        )
    else:
        thread_id = await _owned_thread_id(client, request_id, slack_user_id)
        running = await latest_run(client, thread_id)
        if running is not None and running["status"] not in TERMINAL_RUN_STATUSES:
            return await _result(client, thread_id)

    run = await start_run(client, thread_id=thread_id, requester=requester, text=request)
    await wait_for_run(client, run, timeout_seconds=_RUN_WAIT_SECONDS)
    return await _result(client, thread_id)


@mcp.tool(annotations=ToolAnnotations(title="Get access request status", read_only_hint=True, idempotent_hint=True))
async def get_access_request_status(
    request_id: Annotated[str, Field(description="request_id returned by request_access.")],
) -> AccessRequestResult:
    """Get the status and result of an access request; waits up to 20 seconds for a running one to finish."""
    slack_user_id = _signed_in_claims()["slack_user_id"]
    client = _langgraph(slack_user_id)
    thread_id = await _owned_thread_id(client, request_id, slack_user_id)
    run = await latest_run(client, thread_id)
    if run is not None and run["status"] not in TERMINAL_RUN_STATUSES:
        await wait_for_run(client, run, timeout_seconds=_RUN_WAIT_SECONDS)
    return await _result(client, thread_id)
