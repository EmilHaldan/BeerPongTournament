"""DAL functions for match results."""

from __future__ import annotations

from beerpong_api.db.client import get_container
from beerpong_api.db.models import KNOCKOUT_TIE_MESSAGE, HeatState, MatchCreate, MatchResult


class DuplicateMatchError(Exception):
    """Raised when a match for the same team pair (or shuffled table) + heat already exists."""


_DUPLICATE_MATCH_MESSAGE = "Match has already been submitted, talk to Emil or Sophia to reset it"


def _normalize_team_name(name: str) -> str:
    """Normalize a team name: strip whitespace and title-case."""
    return name.strip().title()


def _match_exists_for_heat(team1: str, team2: str, heat: int) -> bool:
    """Return True if a match already exists for the unordered team pair at ``heat``."""
    container = get_container()
    query = (
        "SELECT c.team1_name, c.team2_name FROM c "
        "WHERE c.tournamentId = 'default' AND c.heat = @heat"
    )
    parameters: list[dict[str, object]] = [{"name": "@heat", "value": heat}]
    items = container.query_items(
        query=query,
        parameters=parameters,
        enable_cross_partition_query=False,
    )
    target = frozenset({team1, team2})
    for item in items:  # pyright: ignore[reportUnknownVariableType, reportGeneralTypeIssues]
        existing = frozenset(
            {
                item.get("team1_name"),  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                item.get("team2_name"),  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            }
        )
        if existing == target:
            return True
    return False


def _insert_shuffled_match(payload: MatchCreate, state: HeatState) -> MatchResult:
    """Persist a shuffled-mode result for one table of the current heat.

    The match is identified by heat + table. The submitted player ids must equal
    the stored lineup for that table (in the 1v1 knockout: one id per side); team names
    are taken from the lineup ("Alice & Bob" / the player's name), never from the client.
    The heat is ``state.current_heat``, the same state the lineup is validated against
    (``payload.heat`` is ignored), so a result is never filed under one heat and checked
    against another.

    The duplicate check is check-then-insert, not atomic: two phones submitting
    the same table in the same instant could both pass it. Closing that needs a
    deterministic document id with create-if-absent (``create_item``); the fixed
    mode check has the same limitation.
    """
    # Local imports: dal.players and dal.heat both import this module.
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        get_heat_info,
    )
    from beerpong_api.dal.players import list_players
    from beerpong_api.dal.shuffle import validate_lineup

    if not state.stored_matchups and state.phase == "regular":
        get_heat_info()  # a first read generates and stores the lineup
        state = _get_heat_state()

    scheduled = validate_lineup(
        state, payload.table, payload.team1_player_ids, payload.team2_player_ids
    )

    heat = state.current_heat
    if any(m.heat == heat and m.table == payload.table for m in list_matches()):
        raise DuplicateMatchError(_DUPLICATE_MATCH_MESSAGE)

    known_ids = {p.id for p in list_players()}
    missing = [
        pid
        for pid in (*scheduled.team1_player_ids, *scheduled.team2_player_ids)
        if pid not in known_ids
    ]
    if missing:
        raise ValueError(
            "A scheduled player no longer exists. Reshuffle the heat before recording a score."
        )

    max_cups = state.max_cups
    if payload.team1_score > max_cups or payload.team2_score > max_cups:
        raise ValueError(f"Scores must be between 0 and {max_cups}")
    if state.phase != "regular" and payload.team1_score == payload.team2_score:
        raise ValueError(KNOCKOUT_TIE_MESSAGE)

    match = MatchResult(
        team1_name=scheduled.team1_name,
        team2_name=scheduled.team2_name,
        team1_score=payload.team1_score,
        team2_score=payload.team2_score,
        heat=heat,
        phase=state.phase,
        table=payload.table,
        team1_player_ids=list(scheduled.team1_player_ids),
        team2_player_ids=list(scheduled.team2_player_ids),
    )
    get_container().upsert_item(match.model_dump(by_alias=True))
    if state.phase == "regular":
        # Scoring the last scheduled table starts the cooldown to the next heat.
        from beerpong_api.dal.heat_flow import on_score_recorded

        on_score_recorded()
    elif state.phase == "finals":
        # The Final is a single game: the champion is known, so freeze and complete. The
        # score is already stored, so a lost completing write must not fail the request (the
        # client would retry something that succeeded and hit the duplicate check): the next
        # GET /heat finishes it, and ``champion`` may be null on this response until then.
        from beerpong_api.dal.knockout import complete_if_final_recorded

        complete_if_final_recorded(raise_on_conflict=False)
    # Bracket heats have no cooldown: the admin advances them (POST /heat/start-next).
    return match


def insert_match(payload: MatchCreate) -> MatchResult:
    """Validate, normalise and persist a new match result.

    In shuffled mode the match is identified by heat + table and validated
    against the stored lineup (see ``_insert_shuffled_match``).

    Raises ``DuplicateMatchError`` if a match for the same unordered team
    pair already exists at the same heat. The ``phase`` field is
    server-authoritative — stamped from the current ``HeatState.phase``;
    any client-supplied value is ignored. Tied scores are rejected during
    ``semifinals`` / ``finals``. When a finals match is persisted, the
    tournament is auto-frozen and the phase advances to ``complete``.

    Returns the saved ``MatchResult``.
    """
    # Local import to avoid a circular dependency: dal.heat imports
    # dal.matches.list_matches.
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        _save_heat_state,  # pyright: ignore[reportPrivateUsage]
    )
    from beerpong_api.dal.heat_schedule import refresh_schedule

    current = _get_heat_state()
    if current.mode == "shuffled":
        return _insert_shuffled_match(payload, current)

    team1 = _normalize_team_name(payload.team1_name)
    team2 = _normalize_team_name(payload.team2_name)

    if _match_exists_for_heat(team1, team2, payload.heat):
        raise DuplicateMatchError(_DUPLICATE_MATCH_MESSAGE)

    state = _get_heat_state()
    phase = state.phase

    max_cups = state.max_cups
    if payload.team1_score > max_cups or payload.team2_score > max_cups:
        raise ValueError(f"Scores must be between 0 and {max_cups}")

    # Reject pairs that aren't on the current heat's schedule. Without this,
    # a user whose Register Score tab is stale (heat was advanced server-side
    # while their tab sat open) can submit a pair from the previous heat and
    # the backend happily stores it. Empty stored_matchups means the heat
    # hasn't been seeded yet (e.g. freshly imported roster) — skip the check.
    if state.stored_matchups:
        current_pair = frozenset({team1, team2})
        valid_pairs = {frozenset({mu.team1_name, mu.team2_name}) for mu in state.stored_matchups}
        if current_pair not in valid_pairs:
            raise ValueError(
                f"'{team1}' vs '{team2}' is not a scheduled matchup for heat "
                f"{state.current_heat}. Reload the page and pick teams from the "
                f"current heat's matchups."
            )

    if phase in {"semifinals", "finals"} and payload.team1_score == payload.team2_score:
        raise ValueError(KNOCKOUT_TIE_MESSAGE)

    match = MatchResult(
        team1_name=team1,
        team2_name=team2,
        team1_score=payload.team1_score,
        team2_score=payload.team2_score,
        heat=payload.heat,
        phase=phase,
        table=payload.table,
        # Fixed teams are identified by name; player ids are a shuffled-mode
        # concept and are never trusted here (the delete guard reads them).
    )

    container = get_container()
    doc = match.model_dump(by_alias=True)
    container.upsert_item(doc)

    # Auto-freeze on finals submission. Finals has exactly one matchup;
    # a non-tied scored match means the champion is known.
    # NOTE: re-read state so we pick up any concurrent mutation and avoid
    # overwriting frozen back to False when we save the phase change.
    if phase == "finals":
        fresh = _get_heat_state()
        fresh.frozen = True
        fresh.phase = "complete"
        _save_heat_state(fresh)

    # The fixed-mode forecast depends on the recorded results and the phase.
    refresh_schedule()
    return match


def list_matches() -> list[MatchResult]:
    """Return all match results."""
    container = get_container()
    query = "SELECT * FROM c WHERE c.tournamentId = 'default' ORDER BY c.created_at DESC"
    items = container.query_items(query=query, enable_cross_partition_query=False)
    return [MatchResult(**item) for item in items]  # pyright: ignore[reportUnknownArgumentType, reportGeneralTypeIssues]


def delete_match(match_id: str) -> bool:
    """Delete a single match by its ID.

    Returns True if the item was deleted, False if it was not found.
    """
    from azure.cosmos.exceptions import (
        CosmosResourceNotFoundError,  # pyright: ignore[reportMissingImports]
    )

    container = get_container()
    try:
        container.delete_item(item=match_id, partition_key="default")  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        return True
    except CosmosResourceNotFoundError:
        return False


def reset_matches() -> int:
    """Delete every match in the default tournament.

    Returns the number of deleted documents.
    """
    container = get_container()
    query = "SELECT c.id FROM c WHERE c.tournamentId = 'default'"
    items = list(container.query_items(query=query, enable_cross_partition_query=False))  # pyright: ignore[reportUnknownArgumentType, reportArgumentType]
    for item in items:
        container.delete_item(item=item["id"], partition_key="default")  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return len(items)
