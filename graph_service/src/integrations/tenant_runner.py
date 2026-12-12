"""Run graph ingestion per tenant using ``app_integrations`` configuration."""

from __future__ import annotations

import logging

from integrations.apps import INGESTION_BY_APP
from integrations.core.pipeline import run_ingestion
from integrations.graph_db import tenant_graph
from integrations.tenant_plans import AppIntegrationPlan, TenantFetchPlan, load_tenant_fetch_plans

logger = logging.getLogger(__name__)


async def _fetch_integration(
    plan: TenantFetchPlan, integration: AppIntegrationPlan, *, skip_resource_access: bool
) -> bool:
    """Ingest one app of a tenant. False when the app has no ingestion or its config is incomplete."""
    app_name = integration.app_name
    ingestion_class = INGESTION_BY_APP.get(app_name)
    if ingestion_class is None:
        logger.info("app_fetch_skipped_no_ingestion app=%s tenant_id=%s", app_name, plan.tenant_id)
        return False
    ingestion = ingestion_class.from_config(integration.config)
    if ingestion is None:
        logger.warning("app_fetch_skipped_incomplete_config app=%s tenant_id=%s", app_name, plan.tenant_id)
        return False

    logger.info("app_fetch_start app=%s tenant_id=%s", app_name, plan.tenant_id)
    ctx = await run_ingestion(
        ingestion,
        tenant_id=plan.tenant_id,
        tenant_name=plan.tenant_name,
        skip_resource_access=skip_resource_access,
    )
    logger.info(
        "app_fetch_complete app=%s tenant_id=%s connection=%s",
        app_name,
        plan.tenant_id,
        ctx.connection["external_id"],
    )
    return True


async def fetch_tenant(plan: TenantFetchPlan, *, skip_resource_access: bool = False) -> int:
    """Rebuild a tenant's graph from its app integrations. Returns how many apps were ingested."""
    if not plan.integrations:
        logger.info("tenant_fetch_skipped_no_integrations tenant_id=%s name=%s", plan.tenant_id, plan.tenant_name)
        return 0

    ingested = 0
    async with tenant_graph(plan.tenant_id):
        for integration in plan.integrations:
            ingested += await _fetch_integration(plan, integration, skip_resource_access=skip_resource_access)
    logger.info("tenant_fetch_complete tenant_id=%s apps=%s", plan.tenant_id, ingested)
    return ingested


async def fetch_all_tenants(*, app: str | None = None, skip_resource_access: bool = False) -> int:
    """Load tenants from Postgres and ingest each tenant's apps, or only ``app``. Returns how many were ingested."""
    plans = await load_tenant_fetch_plans()
    if not plans:
        logger.warning("no_tenants_in_database")
    if app is not None:
        for plan in plans:
            plan.integrations = [item for item in plan.integrations if item.app_name == app]
    return sum([await fetch_tenant(plan, skip_resource_access=skip_resource_access) for plan in plans])
