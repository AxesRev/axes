"""CLI: rebuild every tenant's ArcadeDB graph database.

Run from repo root:

    uv run --package aegra-graph-service python -m integrations.fetcher
    uv run fetch-graph

For each row in ``tenants``, reads ``app_integrations`` and runs each app's ingestion (see ``integrations.apps``).

Options for a partial graph (the tenant's database is still rebuilt from scratch):

    --app salesforce          only this app
    --skip-resource-access    without who can reach each record or repository
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from integrations.apps import INGESTION_BY_APP
from integrations.graph_db import setup_graph, teardown_graph
from integrations.tenant_runner import fetch_all_tenants

logger = logging.getLogger(__name__)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rebuild every tenant's graph database.")
    parser.add_argument("--app", choices=sorted(INGESTION_BY_APP), help="ingest only this app")
    parser.add_argument("--skip-resource-access", action="store_true", help="leave out access to single resources")
    return parser.parse_args()


async def _run(args: argparse.Namespace) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logger.info("fetch_graph_start")
    await setup_graph()
    try:
        ingested = await fetch_all_tenants(app=args.app, skip_resource_access=args.skip_resource_access)
    finally:
        await teardown_graph()
    if args.app and not ingested:
        logger.error("no_app_integrations_ingested app=%s", args.app)
        raise SystemExit(1)
    logger.info("fetch_graph_complete")


def main() -> None:
    asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    main()
