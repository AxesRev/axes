"""Write the org's Salesforce field lists to Redis for the agent's typed Salesforce tool."""

from __future__ import annotations

import asyncio
import logging
import os

import redis.asyncio as redis
from common.salesforce_schema import SCHEMA_TTL_SECONDS, build_salesforce_schema, dumps_schema, schema_key
from simple_salesforce import Salesforce

from integrations.salesforce.settings import get_salesforce_settings
from integrations.salesforce.share_objects import discover_share_pairs

logger = logging.getLogger(__name__)


async def cache_field_schema(sf: Salesforce, *, tenant_id: str) -> None:
    """Describe the grant objects and Share objects and store them under the tenant's key.

    Best effort: the agent rebuilds the lists itself when the key is missing, so a failure here
    only costs the agent's first run a few seconds and never fails ingestion.
    """
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        logger.info("salesforce_field_schema_skipped reason=no_redis_url tenant_id=%s", tenant_id)
        return
    try:
        allowlist = get_salesforce_settings().share_object_allowlist
        share_objects = [share for share, _ in discover_share_pairs(sf, allowlist=allowlist)]
        schema = await asyncio.to_thread(build_salesforce_schema, sf, share_objects)
        client = redis.from_url(url)
        try:
            await client.set(schema_key(tenant_id), dumps_schema(schema), ex=SCHEMA_TTL_SECONDS)
        finally:
            await client.aclose()
        logger.info(
            "salesforce_field_schema_cached tenant_id=%s objects=%s",
            tenant_id,
            len(schema["objects"]),
        )
    except Exception:  # noqa: BLE001 - best effort, see docstring
        logger.warning("salesforce_field_schema_failed tenant_id=%s", tenant_id, exc_info=True)
