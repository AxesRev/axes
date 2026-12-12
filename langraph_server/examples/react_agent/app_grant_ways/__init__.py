"""Grant ways only one app has, next to the generic ones in ``grant_ways`` (HAS_PERMISSION holders).

An app's rules can give access that no edge states, such as Salesforce managers getting what their reports have. Each
such rule is a ``GrantWaySource``: it finds its ways in the graph and returns them as ordinary ``GrantWay`` rows. The
subject of a way is what a user has to hold (a group, a profile), so "the requester already holds this" and peer
analysis work on it like on any other way.

To add one, write the function in the app's module and list it in ``GRANT_WAY_SOURCES_BY_APP``.
"""

from __future__ import annotations

from typing import Protocol

from examples.react_agent.app_grant_ways.salesforce import fetch_via_manager_ways
from examples.react_agent.grant_ways import GrantWay


class GrantWaySource(Protocol):
    async def __call__(
        self, *, tenant_id: str, scope_external_id: str, resource_external_ids: list[str], permission: str
    ) -> list[GrantWay]: ...


GRANT_WAY_SOURCES_BY_APP: dict[str, tuple[GrantWaySource, ...]] = {
    "salesforce": (fetch_via_manager_ways,),
}


async def fetch_app_grant_ways(
    app: str, *, tenant_id: str, scope_external_id: str, resource_external_ids: list[str], permission: str
) -> list[GrantWay]:
    """Every way the app's own rules add for the requested access."""
    ways: list[GrantWay] = []
    for source in GRANT_WAY_SOURCES_BY_APP.get(app, ()):
        ways += await source(
            tenant_id=tenant_id,
            scope_external_id=scope_external_id,
            resource_external_ids=resource_external_ids,
            permission=permission,
        )
    return ways
