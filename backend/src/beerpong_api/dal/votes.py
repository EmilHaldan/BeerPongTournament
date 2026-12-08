"""Vote-to-start documents.

One document per (heat, player) in the state container, never inside the
``heat_state`` document: two phones voting in the same instant each write their
own document, so neither vote can be lost to a read-modify-write race. Casting is
an idempotent upsert on a deterministic id; withdrawing deletes it.

Pure storage: the voting rules (who may vote, thresholds, starting the timer)
live in ``dal/heat_flow.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from azure.cosmos.exceptions import (
    CosmosResourceNotFoundError,  # pyright: ignore[reportMissingImports]
)

from beerpong_api.db.client import get_state_container

_VOTE_TYPE = "vote"


def _vote_id(heat: int, player_id: str) -> str:
    return f"vote:{heat}:{player_id}"


def _vote_docs(heat: int | None = None) -> list[dict[str, object]]:
    """Vote documents, only those of ``heat`` when given (filtered by the query, not here)."""
    if heat is None:
        query = "SELECT * FROM c WHERE c.tournamentId = 'default' AND c.type = 'vote'"
        parameters: list[dict[str, object]] | None = None
    else:
        query = (
            "SELECT * FROM c WHERE c.tournamentId = 'default' AND c.type = 'vote' "
            "AND c.heat = @heat"
        )
        parameters = [{"name": "@heat", "value": heat}]
    items = get_state_container().query_items(
        query=query,
        parameters=parameters,
        enable_cross_partition_query=False,
    )
    return [
        dict(item)  # pyright: ignore[reportUnknownArgumentType]
        for item in items  # pyright: ignore[reportUnknownVariableType, reportGeneralTypeIssues]
        if item.get("type") == _VOTE_TYPE  # pyright: ignore[reportUnknownMemberType]
    ]


def list_votes(heat: int) -> list[str]:
    """Player ids that currently vote to start ``heat``, earliest vote first."""
    docs = _vote_docs(heat)
    docs.sort(key=lambda d: (str(d.get("voted_at", "")), str(d.get("player_id", ""))))
    return [str(d["player_id"]) for d in docs]


def put_vote(heat: int, player_id: str) -> None:
    """Record a vote (idempotent: voting twice rewrites the same document)."""
    get_state_container().upsert_item(
        {
            "id": _vote_id(heat, player_id),
            "type": _VOTE_TYPE,
            "tournamentId": "default",
            "heat": heat,
            "player_id": player_id,
            "voted_at": datetime.now(UTC).isoformat(),
        }
    )


def _delete_doc(doc_id: str) -> None:
    try:
        get_state_container().delete_item(item=doc_id, partition_key="default")
    except CosmosResourceNotFoundError:
        # Already gone (a concurrent withdraw or clear): the end state is what we wanted.
        return


def remove_vote(heat: int, player_id: str) -> None:
    """Withdraw a vote; a no-op when none exists."""
    _delete_doc(_vote_id(heat, player_id))


def clear_votes(*, before_heat: int | None = None) -> None:
    """Delete votes: every heat's, or only those for heats before ``before_heat``.

    The all-heats form is for a changed lineup or a reset. After an advance pass the new
    heat as ``before_heat`` so a vote already cast for it survives.
    """
    for doc in _vote_docs():
        heat = doc.get("heat")
        if before_heat is not None and not (isinstance(heat, int) and heat < before_heat):
            continue
        _delete_doc(str(doc["id"]))
