from __future__ import annotations

from typing import Any

import pytest

from integrations.core import graph_writer


@pytest.fixture
def graph_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[dict[str, Any]]]]:
    """Every (query, rows) the writer sends, in order."""
    calls: list[tuple[str, list[dict[str, Any]]]] = []

    async def record(query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        calls.append((query, params["rows"]))
        return []

    monkeypatch.setattr(graph_writer, "graph_query", record)
    return calls
