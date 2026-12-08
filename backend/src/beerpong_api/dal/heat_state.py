"""Access to the heat-state document: the single place that reads and writes it.

A leaf module: it imports only ``db`` (container + models), never another ``dal`` module,
so any DAL module can use it without creating an import cycle.

Writes come in two flavours:

* ``save_state`` -- a plain upsert, for whole-document admin transitions (reset, mode switch).
* ``update_state_if`` / ``save_state_if_unchanged`` -- etag-guarded, so a concurrent writer
  can neither be clobbered nor make a write apply twice.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from azure.core import MatchConditions
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,  # pyright: ignore[reportMissingImports]
)

from beerpong_api.db.client import get_state_container
from beerpong_api.db.models import HeatState

logger = logging.getLogger(__name__)

_STATE_WRITE_ATTEMPTS = 3


class HeatStateConflictError(Exception):
    """A guarded heat-state write lost the etag race on every attempt (HTTP 503, retry)."""


def _get_state_versioned() -> tuple[HeatState, str | None]:
    """Load the heat state plus its ``_etag`` (None when the container reports none)."""
    container = get_state_container()
    items = container.query_items(
        query="SELECT * FROM c WHERE c.tournamentId = 'default'",
        enable_cross_partition_query=False,
    )
    for item in items:  # pyright: ignore[reportUnknownVariableType, reportGeneralTypeIssues]
        if item.get("id") == "heat_state":  # pyright: ignore[reportUnknownMemberType]
            etag = item.get("_etag")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            return HeatState(**item), (  # pyright: ignore[reportUnknownArgumentType]
                str(etag) if etag else None  # pyright: ignore[reportUnknownArgumentType]
            )
    return HeatState(), None


def get_state() -> HeatState:
    """Load the current heat state from the DB, or return defaults."""
    return _get_state_versioned()[0]


def get_appg_min_games() -> int:
    """Return the minimum games a player needs before an APPG is reported."""
    return get_state().appg_min_games


def save_state(state: HeatState) -> None:
    """Persist the heat state document (unconditional upsert)."""
    container = get_state_container()
    doc = state.model_dump(by_alias=True)
    container.upsert_item(doc)


def save_state_if_unchanged(state: HeatState, etag: str | None) -> bool:
    """Persist ``state`` only if the stored document still carries ``etag``.

    Returns False when someone else wrote in between (Cosmos answers 412). Without
    an etag (a container that reports none, or no document yet) this is a plain upsert.
    """
    if etag is None:
        save_state(state)
        return True
    try:
        get_state_container().upsert_item(
            state.model_dump(by_alias=True),
            etag=etag,
            match_condition=MatchConditions.IfNotModified,
        )
    except CosmosAccessConditionFailedError:
        return False
    return True


def update_state_if(
    guard: Callable[[HeatState], bool],
    update: Callable[[HeatState], HeatState],
    *,
    raise_on_conflict: bool = False,
) -> tuple[HeatState, bool]:
    """Guarded read-modify-write of the heat document: ``(latest_state, applied)``.

    Re-reads the latest state, applies ``update`` only while ``guard`` holds for it, and
    writes with an etag condition, so a concurrent writer can neither be clobbered nor
    make this write apply twice. A lost race is retried against the new state (the guard
    is re-evaluated); after repeated losses nothing is written and ``applied`` is False,
    or ``HeatStateConflictError`` is raised when the caller cannot tolerate a silent miss
    (``raise_on_conflict``). A guard that fails is never an error.
    """
    for _ in range(_STATE_WRITE_ATTEMPTS):
        state, etag = _get_state_versioned()
        if not guard(state):
            return state, False
        updated = update(state)
        if save_state_if_unchanged(updated, etag):
            return updated, True
    logger.warning("Heat state write lost the race %d times; giving up", _STATE_WRITE_ATTEMPTS)
    if raise_on_conflict:
        raise HeatStateConflictError("Heat state is busy; retry the request")
    return get_state(), False
