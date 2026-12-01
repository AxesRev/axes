"""Per-tenant ArcadeDB access for the agent.

Every call runs as the tenant's read-only ArcadeDB user against the tenant's own
database, so ArcadeDB refuses writes and any other tenant's data whatever the query.

* ``read_graph`` runs the agent's fixed Cypher over Bolt with the official neo4j driver.
* ``graph_tools`` exposes ArcadeDB's built-in MCP ``query`` and ``get_schema`` tools to the
  LLM with the database argument pinned to the tenant's database. Before an LLM's Cypher
  runs, LangChain's ``CypherQueryCorrector`` checks each hop against the links that exist
  in the tenant's data: it flips a reversed arrow, and a hop with no such link is refused
  with the list of links that do exist.
"""

from __future__ import annotations

import base64
import logging
import time
from typing import Any, Literal

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain.mcp import MCPAdapter
from langchain_core.tools import BaseTool, StructuredTool
from langchain_neo4j.chains.graph_qa.cypher_utils import CypherQueryCorrector, Schema
from neo4j import READ_ACCESS, AsyncDriver, AsyncGraphDatabase
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable, SessionExpired
from pydantic import BaseModel, Field

from aegra_api.settings import settings
from common.graph_tenancy import tenant_database, tenant_reader_password, tenant_reader_user

logger = logging.getLogger(__name__)

QUERY_TOOL_NAME = "query_graph"
SCHEMA_TOOL_NAME = "get_graph_schema"
_MCP_QUERY_TOOL = "query"
_MCP_SCHEMA_TOOL = "get_schema"

_drivers: dict[str, AsyncDriver] = {}

# (start label, edge type, end label) for every link present in the data. One scan of all edges,
# cached per database; ingestion recreating the database also resets the cache (see _reset_driver).
_LINKS_QUERY = "MATCH (a)-[r]->(b) RETURN DISTINCT labels(a)[0] AS start, type(r) AS type, labels(b)[0] AS end"
_LINKS_TTL_SECONDS = 600
_links: dict[str, tuple[float, list[Schema]]] = {}


def _tenant_key() -> str:
    key = settings.app.ARCADEDB_TENANT_KEY.strip()
    if not key:
        raise RuntimeError("ARCADEDB_TENANT_KEY is not configured")
    return key


def _credentials(tenant_id: str) -> tuple[str, str, str]:
    tenant_id = tenant_id.strip()
    if not tenant_id:
        raise RuntimeError("tenant_id is required for graph access")
    return (
        tenant_database(tenant_id),
        tenant_reader_user(tenant_id),
        tenant_reader_password(tenant_id, _tenant_key()),
    )


def _driver(tenant_id: str) -> tuple[AsyncDriver, str]:
    database, user, password = _credentials(tenant_id)
    driver = _drivers.get(database)
    if driver is None:
        driver = AsyncGraphDatabase.driver(settings.app.ARCADEDB_BOLT_URI, auth=(user, password))
        _drivers[database] = driver
    return driver, database


def _is_stale_connection(exc: Exception) -> bool:
    """Ingestion drops and recreates the tenant database and reader user, which kills open connections."""
    if isinstance(exc, (AuthError, ServiceUnavailable, SessionExpired)):
        return True
    if isinstance(exc, Neo4jError):
        code = exc.code or ""
        return code.startswith("Neo.ClientError.Security") or "AUTHENTICATION" in (exc.message or "")
    return False


async def _reset_driver(database: str) -> None:
    _links.pop(database, None)
    driver = _drivers.pop(database, None)
    if driver is not None:
        try:
            await driver.close()
        except Exception as exc:  # noqa: BLE001 - the old driver is already broken
            logger.debug("graph_driver_close_failed database=%s error=%s", database, exc)


async def read_graph(tenant_id: str, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Run a read-only Cypher query on the tenant's graph and return its rows.

    Reconnects once when the cached connection went stale (for example after the graph was re-ingested).
    """
    for attempt in (1, 2):
        driver, database = _driver(tenant_id)
        try:
            async with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
                result = await session.run(query, params or {})
                return [record.data() async for record in result]
        except Exception as exc:
            if attempt == 2 or not _is_stale_connection(exc):
                raise
            logger.warning("graph_driver_stale database=%s error=%s; reconnecting", database, exc)
            await _reset_driver(database)
    raise AssertionError("unreachable")


async def _graph_links(tenant_id: str) -> list[Schema]:
    """Links that exist in the tenant's graph, cached for ``_LINKS_TTL_SECONDS``."""
    database, _, _ = _credentials(tenant_id)
    cached = _links.get(database)
    if cached is not None and time.monotonic() - cached[0] < _LINKS_TTL_SECONDS:
        return cached[1]
    rows = await read_graph(tenant_id, _LINKS_QUERY)
    links = [
        Schema(row["start"], row["type"], row["end"])
        for row in rows
        if row.get("start") and row.get("type") and row.get("end")
    ]
    _links[database] = (time.monotonic(), links)
    return links


def check_cypher_links(query: str, links: list[Schema]) -> tuple[str, str]:
    """Run ``CypherQueryCorrector`` on an LLM's Cypher.

    Returns ``(query_to_run, note)``. ``query_to_run`` is empty when a hop uses a link the
    graph has no data for; ``note`` then says why and lists the links that exist. Hops with
    variable length (``*``) are not checked by the corrector.
    """
    if not links:
        return query, ""
    try:
        corrected = CypherQueryCorrector(links)(query)
    except Exception as exc:  # noqa: BLE001 - a corrector bug must not block the query
        logger.warning("cypher_corrector_failed error=%s query=%s", exc, query)
        return query, ""
    if not corrected:
        existing = "\n".join(f"(:{link.left_node})-[:{link.relation}]->(:{link.right_node})" for link in links)
        return "", (
            "Query not run: one of its hops uses a link (node type, edge type, node type, in that direction) "
            f"that does not exist in this graph. Links that exist:\n{existing}"
        )
    if corrected != query:
        return (
            corrected,
            f"Note: an arrow pointed the wrong way for this graph, so this query ran instead:\n{corrected}\n\n",
        )
    return query, ""


def _mcp_client(tenant_id: str) -> Client[Any]:
    _, user, password = _credentials(tenant_id)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    url = settings.app.ARCADEDB_HTTP_URL.rstrip("/") + "/api/v1/mcp"
    return Client(StreamableHttpTransport(url, headers={"Authorization": f"Basic {token}"}))


def _tool_text(result: Any) -> str:
    content = result[0] if isinstance(result, tuple) else result
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text", "")) if isinstance(block, dict) else str(block)
            for block in content
            if not isinstance(block, dict) or block.get("type") == "text"
        )
    return str(content)


class _QueryArgs(BaseModel):
    query: str = Field(description="Read-only query against the access graph. Use Cypher unless SQL is simpler.")
    language: Literal["cypher", "sql"] = Field(default="cypher", description="Query language")
    limit: int = Field(default=200, ge=1, le=1000, description="Maximum rows to return")


async def graph_tools(tenant_id: str) -> list[BaseTool]:
    """LLM tools backed by ArcadeDB's MCP server, pinned to the tenant's database."""
    database, _, _ = _credentials(tenant_id)
    mcp_tools = {tool.name: tool for tool in await MCPAdapter(_mcp_client(tenant_id)).list_tools()}
    query_tool = mcp_tools.get(_MCP_QUERY_TOOL)
    schema_tool = mcp_tools.get(_MCP_SCHEMA_TOOL)
    if query_tool is None or schema_tool is None:
        logger.warning("graph_tools: ArcadeDB MCP tools missing, found=%s", sorted(mcp_tools))
        return []

    async def query_graph(query: str, language: str = "cypher", limit: int = 200) -> str:
        note = ""
        if language == "cypher":
            try:
                links = await _graph_links(tenant_id)
            except Exception as exc:  # noqa: BLE001 - without links the query just runs unchecked
                logger.warning("graph_links_failed database=%s error=%s", database, exc)
                links = []
            query, note = check_cypher_links(query, links)
            if not query:
                logger.info("query_graph: corrector refused query database=%s", database)
                return note
            if note:
                logger.info("query_graph: corrector reversed an arrow database=%s", database)
        result = await query_tool.ainvoke({"database": database, "language": language, "query": query, "limit": limit})
        return note + _tool_text(result)

    async def get_graph_schema() -> str:
        return _tool_text(await schema_tool.ainvoke({"database": database}))

    return [
        StructuredTool.from_function(
            coroutine=query_graph,
            name=QUERY_TOOL_NAME,
            description=(
                "Run a read-only Cypher (or SQL) query on this tenant's access graph "
                "(identities, groups, profiles, resources and HAS_PERMISSION grants). Returns JSON records."
            ),
            args_schema=_QueryArgs,
        ),
        StructuredTool.from_function(
            coroutine=get_graph_schema,
            name=SCHEMA_TOOL_NAME,
            description="List the access graph's vertex and edge types with their indexes.",
        ),
    ]
