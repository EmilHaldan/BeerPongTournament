"""Shared test fixtures – mock Cosmos DB container so tests run without Azure credentials."""

from __future__ import annotations

from typing import Any

import pytest
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceNotFoundError,
)

from beerpong_api.dal.heat import _save_heat_state  # pyright: ignore[reportPrivateUsage]
from beerpong_api.db.client import (
    set_container,
    set_players_container,
    set_state_container,
    set_teams_container,
)
from beerpong_api.db.models import DEFAULT_TABLES_BY_MODE, HeatState


class FakeContainer:
    """In-memory replacement for the Cosmos ContainerProxy.

    With ``track_etags`` every upsert stamps a fresh ``_etag`` on the stored document and an
    upsert carrying ``etag`` + ``match_condition`` is refused with Cosmos' 412 when the
    stored etag moved (the state container uses this to test conditional writes).
    """

    def __init__(self, *, track_etags: bool = False) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._track_etags = track_etags
        self._etag_counter = 0

    def upsert_item(self, body: dict[str, object], **kwargs: object) -> dict[str, object]:
        doc_id = str(body.get("id", ""))
        doc = dict(body)
        if self._track_etags:
            etag = kwargs.get("etag")
            if etag is not None and doc_id in self._items and self._items[doc_id]["_etag"] != etag:
                raise CosmosAccessConditionFailedError(
                    status_code=412, message="etag precondition failed"
                )
            self._etag_counter += 1
            doc["_etag"] = f'"{self._etag_counter}"'
        self._items[doc_id] = doc
        return dict(doc)

    def query_items(
        self,
        query: str,
        parameters: list[dict[str, object]] | None = None,
        *,
        enable_cross_partition_query: bool = False,
        **kwargs: object,
    ) -> list[dict[str, Any]]:
        # Simple filter: return all items for the default tournament
        if "SELECT c.id FROM c" in query:
            return [{"id": item["id"]} for item in self._items.values()]

        # Honor @id and @team_id parameters used by the Phase 3 DAL queries.
        # Real Cosmos honors the WHERE clause; the fake must too for the DAL
        # tests that rely on point lookups.
        params = {p["name"]: p.get("value") for p in (parameters or [])}
        items: list[dict[str, Any]] = list(self._items.values())
        if "@id" in params:
            items = [i for i in items if i.get("id") == params["@id"]]
        if "@team_id" in params:
            items = [i for i in items if i.get("team_id") == params["@team_id"]]
        if "@heat" in params:
            items = [i for i in items if i.get("heat") == params["@heat"]]
        return items

    def delete_item(
        self, item: str | dict[str, object], partition_key: str | object, **kwargs: object
    ) -> None:
        item_id = item if isinstance(item, str) else str(item.get("id", ""))
        if item_id not in self._items:
            raise CosmosResourceNotFoundError(status_code=404, message="not found")
        self._items.pop(item_id)


@pytest.fixture(autouse=True)
def _fake_db() -> FakeContainer:
    """Inject FakeContainers for matches, teams, state, and players before every test."""
    matches = FakeContainer()
    teams = FakeContainer()
    state = FakeContainer(track_etags=True)
    players = FakeContainer()
    set_container(matches)  # pyright: ignore[reportArgumentType]
    set_teams_container(teams)  # pyright: ignore[reportArgumentType]
    set_state_container(state)  # pyright: ignore[reportArgumentType]
    set_players_container(players)  # pyright: ignore[reportArgumentType]
    return matches


@pytest.fixture
def fixed_mode() -> None:
    """Start from an explicit Fixed Teams state (a fresh state defaults to shuffled)."""
    _save_heat_state(HeatState(mode="fixed", tables=DEFAULT_TABLES_BY_MODE["fixed"]))
