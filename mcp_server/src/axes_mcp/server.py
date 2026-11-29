"""The Axes MCP server: the Slack access-request agent, exposed as MCP tools.

This is a channel adapter, like the Slack bot. It resolves the signed-in Slack user
into a ``Requester`` and runs the same LangGraph ``agent``; the replies come back as
the tool result instead of Slack messages.

Runs are started in the background and waited on for at most ``RUN_WAIT_SECONDS``,
because API Gateway cuts requests at 30 seconds. A run that takes longer is reported
as ``running`` and its result is read later with ``get_access_request_status``.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from langgraph_sdk import get_client
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from axes_mcp.config import mcp_settings
from axes_mcp.db import session_scope
from axes_mcp.slack_auth import build_slack_auth
from common.agent_runs import (
    TERMINAL_RUN_STATUSES,
    Requester,
    create_thread_id,
    latest_run,
    outcome_from_replies,
    start_run,
    thread_replies,
    wait_for_run,
)
from common.slack_identity import resolve_slack_requester

logger = logging.getLogger(__name__)

CHANNEL = "mcp"

Status = Literal[
    "running",
    "approved",
    "denied",
    "no_permission_detected",
    "unsupported_app",
    "action_required",
    "failed",
]


class AccessRequestResult(BaseModel):
    """Where an access request stands."""

    request_id: str = Field(description="Pass to get_access_request_status, or to request_access to follow up.")
    status: Status = Field(
        description=(
            "running: still being processed, call get_access_request_status. "
            "approved: Axes decided to grant and ran the grant (see grant_result). "
            "denied: Axes decided not to grant (see justification). "
            "no_permission_detected: Axes could not tell which permission is needed; follow up with details. "
            "unsupported_app: the request is for an app Axes does not manage. "
            "action_required: the user must do something first (see connect_url). "
            "failed: the run failed; try again."
        )
    )
    message: str = Field(description="Human-readable summary to show the user.")
    requirements: list[dict[str, Any]] = Field(
        default_factory=list, description="The permissions Axes detected for the request."
    )
    justification: str = Field(default="", description="Why Axes granted or denied the request.")
    grant_result: str = Field(default="", description="What the grant step reported, when approved.")
    replies: list[str] = Field(default_factory=list, description="The agent's raw replies, as Slack would show them.")
    connect_url: str = Field(default="", description="Link the user must open, when status is action_required.")


mcp = FastMCP(
    name="Axes",
    instructions=(
        "Axes handles access requests for the user's company apps (for example GitHub and Salesforce). "
        "When the user, or a task you are doing for them, needs a permission they do not have, call "
        "request_access with a plain-language description: which app, which resource, what level of "
        "access, and why. Axes evaluates the request against company policy and grants it when allowed. "
        "If the result is 'running', call get_access_request_status with the request_id until it is done. "
        "Never request access the user did not need for their task."
    ),
    auth=build_slack_auth(),
)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "healthy", "service": "axes_mcp"})


def _signed_in_slack_user() -> tuple[str, str, str]:
    token = get_access_token()
    claims = token.claims if token is not None else {}
    slack_user_id = str(claims.get("slack_user_id") or "")
    team_id = str(claims.get("slack_team_id") or "")
    if not slack_user_id or not team_id:
        raise ToolError("Sign in with Slack to use Axes.")
    return slack_user_id, team_id, str(claims.get("email") or "")


def _langgraph(requester_slack_user_id: str) -> Any:
    return get_client(url=mcp_settings.LANGGRAPH_API_URL, headers={"X-Slack-User-ID": requester_slack_user_id})


async def _owned_thread_id(client: Any, request_id: str, slack_user_id: str) -> str:
    try:
        thread = await client.threads.get(request_id)
    except Exception as exc:  # noqa: BLE001 — unknown ids and server errors both mean "not yours"
        logger.info("mcp_thread_lookup_failed request_id=%s error=%s", request_id, exc)
        raise ToolError(f"Unknown request_id {request_id!r}.") from exc
    metadata = thread.get("metadata") or {}
    if metadata.get("channel") != CHANNEL or metadata.get("slack_user_id") != slack_user_id:
        raise ToolError(f"Unknown request_id {request_id!r}.")
    return thread["thread_id"]


def _result_from_outcome(request_id: str, replies: list[str]) -> AccessRequestResult:
    outcome = outcome_from_replies(replies)
    base = {
        "request_id": request_id,
        "requirements": outcome.requirements,
        "justification": outcome.justification,
        "grant_result": outcome.grant_result,
        "replies": outcome.replies,
    }
    match outcome.decision:
        case "approved":
            message = "Axes approved the request and ran the grant."
            if outcome.grant_result:
                message = f"{message}\n\n{outcome.grant_result}"
            return AccessRequestResult(status="approved", message=message, **base)
        case "denied":
            message = "Axes did not grant the request."
            if outcome.justification:
                message = f"{message} {outcome.justification}"
            return AccessRequestResult(status="denied", message=message, **base)
        case "no_permission_detected":
            return AccessRequestResult(
                status="no_permission_detected",
                message=(
                    "Axes could not tell which permission this request needs. Call request_access again with "
                    "this request_id and say which app, resource and access level you need."
                ),
                **base,
            )
        case "unsupported_app":
            return AccessRequestResult(status="unsupported_app", message="\n\n".join(replies), **base)
        case _:
            return AccessRequestResult(
                status="failed", message="Axes finished without a reply. Please try again.", **base
            )


async def _current_result(client: Any, thread_id: str) -> AccessRequestResult:
    run = await latest_run(client, thread_id)
    if run is None:
        return AccessRequestResult(request_id=thread_id, status="failed", message="No run found for this request.")
    run_status = str(run.get("status") or "")
    if run_status not in TERMINAL_RUN_STATUSES:
        return AccessRequestResult(
            request_id=thread_id,
            status="running",
            message="Axes is still working on this request. Call get_access_request_status with this request_id.",
        )
    if run_status != "success":
        logger.warning("mcp_run_not_successful thread_id=%s status=%s", thread_id, run_status)
        return AccessRequestResult(
            request_id=thread_id,
            status="failed",
            message=f"Axes could not finish this request (run {run_status}). Please try again.",
        )
    return _result_from_outcome(thread_id, await thread_replies(client, thread_id))


@mcp.tool(
    annotations=ToolAnnotations(
        title="Request access",
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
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
        str | None,
        Field(description="request_id of an earlier request, to follow up or add details in the same conversation."),
    ] = None,
) -> AccessRequestResult:
    """Ask Axes for access to a company app on behalf of the signed-in user.

    Axes works out which permission the request needs, evaluates it against company policy, and grants it
    when allowed. This is the same agent employees use in Slack.
    """
    slack_user_id, team_id, email = _signed_in_slack_user()
    async with session_scope() as session:
        resolution = await resolve_slack_requester(
            session,
            slack_user_id=slack_user_id,
            team_id=team_id,
            integrations_public_url=mcp_settings.integrations_public_url,
            email=email,
        )
    if not resolution.workspace_registered:
        raise ToolError("Your Slack workspace has not installed Axes.")
    if resolution.requester is None:
        return AccessRequestResult(
            request_id=request_id or "",
            status="action_required",
            message=(
                "Before Axes can act on your behalf it needs to know your GitHub account. "
                f"Open this link to connect it, then send the request again: {resolution.connect_url}"
            ),
            connect_url=resolution.connect_url,
        )
    requester: Requester = resolution.requester

    client = _langgraph(slack_user_id)
    if request_id:
        thread_id = await _owned_thread_id(client, request_id, slack_user_id)
        run = await latest_run(client, thread_id)
        if run is not None and str(run.get("status") or "") not in TERMINAL_RUN_STATUSES:
            return await _current_result(client, thread_id)
    else:
        thread_id = await create_thread_id(
            client,
            {"channel": CHANNEL, "slack_user_id": slack_user_id, "tenant_id": requester.tenant_id},
        )

    run_id = await start_run(client, thread_id=thread_id, requester=requester, text=request)
    logger.info("mcp_run_started thread_id=%s run_id=%s user=%s", thread_id, run_id, slack_user_id)
    await wait_for_run(client, thread_id=thread_id, run_id=run_id, timeout_seconds=mcp_settings.RUN_WAIT_SECONDS)
    return await _current_result(client, thread_id)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get access request status",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def get_access_request_status(
    request_id: Annotated[str, Field(description="request_id returned by request_access.")],
    wait_seconds: Annotated[
        float,
        Field(description="How long to wait for a running request to finish before answering (0-20).", ge=0, le=20),
    ] = 15,
) -> AccessRequestResult:
    """Get the status and result of an access request made with request_access."""
    slack_user_id, _, _ = _signed_in_slack_user()
    client = _langgraph(slack_user_id)
    thread_id = await _owned_thread_id(client, request_id, slack_user_id)
    run = await latest_run(client, thread_id)
    if run is not None and str(run.get("status") or "") not in TERMINAL_RUN_STATUSES:
        await wait_for_run(
            client,
            thread_id=thread_id,
            run_id=run["run_id"],
            timeout_seconds=min(wait_seconds, mcp_settings.RUN_WAIT_SECONDS),
        )
    return await _current_result(client, thread_id)
