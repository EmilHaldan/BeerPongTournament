"""Persisted schedule state: shuffled lineup, next-heat forecast, reshuffle, advance.

``dal/heat.py`` owns the heat document and the fixed-teams scheduler; this
module owns everything that is new with the shuffled mode and the forecast:

* the stored shuffled lineup (generated once per heat, never re-rolled on read),
* the next-heat forecast for BOTH modes, persisted on ``HeatState`` together
  with a fingerprint of its inputs (``forecast_key``) so it is recomputed only
  when something it depends on changed,
* admin reshuffle and promotion of the forecast when the heat advances.

Functions here import ``dal.heat`` lazily (as ``dal.matches`` does) because
``dal.heat`` imports this module.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from beerpong_api.dal import shuffle
from beerpong_api.dal.matches import list_matches
from beerpong_api.dal.players import list_players
from beerpong_api.dal.teams import get_active_team_names
from beerpong_api.db.models import HeatInfo, HeatMatchup, HeatState, MatchResult, Player


class ReshuffleBlockedError(Exception):
    """Raised when a reshuffle is refused because a score is already recorded."""


# ---------------------------------------------------------------------------
# Forecast (both modes)
# ---------------------------------------------------------------------------


def _fixed_inputs_key(state: HeatState, matches: list[MatchResult]) -> str:
    pairs = sorted(tuple(sorted((mu.team1_name, mu.team2_name))) for mu in state.stored_matchups)
    results = sorted((m.id, m.team1_score, m.team2_score) for m in matches)
    payload = repr(
        (
            "fixed",
            state.tables,
            state.current_heat,
            state.phase,
            get_active_team_names(),
            pairs,
            results,
        )
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _fixed_forecast(
    state: HeatState, matches: list[MatchResult]
) -> tuple[list[HeatMatchup], list[str]]:
    """Dry run of the existing fixed-teams scheduler for the next heat.

    The current heat's unrecorded matchups are treated as 0-0 results so the
    scheduler sees those teams as having played (otherwise it would predict the
    same pairings again). Standings are the current ones; real scores that land
    later can still reorder cycle-2+ seeding, which is why the frontend labels
    this "subject to change".
    """
    from beerpong_api.dal.heat import generate_matchups

    recorded = {
        frozenset((m.team1_name, m.team2_name)) for m in matches if m.heat == state.current_heat
    }
    assumed = [
        MatchResult(
            team1_name=mu.team1_name,
            team2_name=mu.team2_name,
            team1_score=0,
            team2_score=0,
            heat=state.current_heat,
        )
        for mu in state.stored_matchups
        if frozenset((mu.team1_name, mu.team2_name)) not in recorded
    ]
    return generate_matchups(matches=[*matches, *assumed])


def ensure_forecast(state: HeatState) -> HeatState:
    """Return ``state`` with a forecast that matches its current inputs.

    A forecast whose ``forecast_key`` still equals the live inputs is served
    as stored (so a refresh never re-rolls it). Otherwise it is recomputed and
    persisted. Knockout phases carry no forecast.
    """
    from beerpong_api.dal.heat import _save_heat_state  # pyright: ignore[reportPrivateUsage]

    matches = list_matches()
    players: list[Player] = []
    if state.mode == "shuffled":
        players = list_players()
        key = shuffle.inputs_key(state, players, matches)
    else:
        key = _fixed_inputs_key(state, matches)

    if state.forecast_key == key:
        return state

    next_matchups: list[HeatMatchup] = []
    next_sitting: list[str] = []
    if state.phase == "regular":
        if state.mode == "shuffled":
            schedule = shuffle.generate_forecast(state, players, matches)
            next_matchups, next_sitting = schedule.matchups, schedule.sitting_out
        else:
            next_matchups, next_sitting = _fixed_forecast(state, matches)

    refreshed = state.model_copy(
        update={
            "next_matchups": next_matchups,
            "next_sitting_out": next_sitting,
            "forecast_key": key,
        }
    )
    _save_heat_state(refreshed)
    return refreshed


def refresh_forecast() -> None:
    """Recompute the persisted forecast now (after an active toggle, settings change...)."""
    from beerpong_api.dal.heat import _get_heat_state  # pyright: ignore[reportPrivateUsage]

    ensure_forecast(_get_heat_state())


# ---------------------------------------------------------------------------
# Shuffled current heat
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ShuffledView:
    """Display-ready slice of the current shuffled heat."""

    state: HeatState
    matchups: list[HeatMatchup]
    teams_recorded: list[str]
    teams_not_recorded: list[str]
    sitting_out: list[str]
    sitting_out_player_ids: list[str]
    next_sitting_out: list[str]
    next_sitting_out_player_ids: list[str]


def _overlay_result(mu: HeatMatchup, match: MatchResult | None) -> HeatMatchup:
    if match is None:
        return mu.model_copy(update={"recorded": False})
    winner = None
    if match.team1_score > match.team2_score:
        winner = mu.team1_name
    elif match.team2_score > match.team1_score:
        winner = mu.team2_name
    return mu.model_copy(
        update={
            "team1_score": match.team1_score,
            "team2_score": match.team2_score,
            "recorded": True,
            "winner": winner,
        }
    )


def _match_as_matchup(match: MatchResult) -> HeatMatchup:
    """A recorded match that has no slot in the stored lineup (legacy / odd data)."""
    return _overlay_result(
        HeatMatchup(
            team1_name=match.team1_name,
            team2_name=match.team2_name,
            table=match.table,
            team1_player_ids=list(match.team1_player_ids),
            team2_player_ids=list(match.team2_player_ids),
        ),
        match,
    )


def build_shuffled_view(state: HeatState) -> ShuffledView:
    """Resolve the shuffled heat: generate the lineup once, overlay scores, add forecast."""
    from beerpong_api.dal.heat import _save_heat_state  # pyright: ignore[reportPrivateUsage]

    players = list_players()
    matches = list_matches()

    # The lineup is generated once and then read back verbatim. An empty stored
    # lineup (fewer than 4 active players) is retried so it fills once players join.
    if not state.stored_matchups and state.phase == "regular":
        schedule = shuffle.generate_lineup(state, players, matches)
        if schedule.matchups or schedule.sitting_out != state.sitting_out:
            state = state.model_copy(
                update={"stored_matchups": schedule.matchups, "sitting_out": schedule.sitting_out}
            )
            _save_heat_state(state)

    state = ensure_forecast(state)

    by_table = {m.table: m for m in matches if m.heat == state.current_heat and m.table is not None}
    matchups = [
        _overlay_result(mu, by_table.get(mu.table) if mu.table is not None else None)
        for mu in state.stored_matchups
    ]
    scheduled_tables = {mu.table for mu in state.stored_matchups}
    matchups.extend(
        _match_as_matchup(m)
        for m in matches
        if m.heat == state.current_heat and m.table not in scheduled_tables
    )

    recorded = [name for mu in matchups if mu.recorded for name in (mu.team1_name, mu.team2_name)]
    pending = [
        name for mu in matchups if not mu.recorded for name in (mu.team1_name, mu.team2_name)
    ]
    return ShuffledView(
        state=state,
        matchups=matchups,
        teams_recorded=sorted(recorded),
        teams_not_recorded=sorted(pending),
        sitting_out=shuffle.display_names(state.sitting_out, players),
        sitting_out_player_ids=list(state.sitting_out),
        next_sitting_out=shuffle.display_names(state.next_sitting_out, players),
        next_sitting_out_player_ids=list(state.next_sitting_out),
    )


def advance_shuffled(state: HeatState) -> HeatState:
    """Move a shuffled tournament to the next heat and persist it.

    The stored forecast is promoted unchanged when none of its inputs moved
    (same active players, tables, lineup and history) and every table of the
    finished heat has a score. Otherwise the next lineup is drawn fresh from
    the recorded history.
    """
    from beerpong_api.dal.heat import _save_heat_state  # pyright: ignore[reportPrivateUsage]

    players = list_players()
    matches = list_matches()
    heat = state.current_heat

    scheduled_tables = {mu.table for mu in state.stored_matchups}
    finished = scheduled_tables <= shuffle.recorded_tables(matches, heat)
    promotable = (
        state.phase == "regular"
        and finished
        and state.forecast_key == shuffle.inputs_key(state, players, matches)
    )

    if promotable:
        next_matchups = state.next_matchups
        next_sitting = state.next_sitting_out
    else:
        upcoming = state.model_copy(update={"current_heat": heat + 1})
        schedule = shuffle.generate_lineup(upcoming, players, matches)
        next_matchups, next_sitting = schedule.matchups, schedule.sitting_out

    advanced = state.model_copy(
        update={
            "current_heat": heat + 1,
            "stored_matchups": next_matchups,
            "sitting_out": next_sitting,
            "heat_timer_started_at": None,
            "next_matchups": [],
            "next_sitting_out": [],
            "forecast_key": None,
        }
    )
    _save_heat_state(advanced)
    return advanced


def reshuffle_current_heat() -> HeatInfo:
    """Redraw every table of the current shuffled heat (admin).

    Raises ``ValueError`` outside shuffled / regular play and
    ``ReshuffleBlockedError`` once any score exists for the heat.
    """
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        _save_heat_state,  # pyright: ignore[reportPrivateUsage]
        get_heat_info,
    )

    state = _get_heat_state()
    if state.mode != "shuffled":
        raise ValueError("Reshuffle is only available in shuffled mode")
    if state.phase != "regular":
        raise ValueError("Reshuffle is not available once the knockout has started")

    matches = list_matches()
    if any(m.heat == state.current_heat for m in matches):
        raise ReshuffleBlockedError(
            "A score has already been recorded for this heat, so it can no longer be reshuffled"
        )

    schedule = shuffle.generate_lineup(state, list_players(), matches, avoid=state.stored_matchups)
    _save_heat_state(
        state.model_copy(
            update={"stored_matchups": schedule.matchups, "sitting_out": schedule.sitting_out}
        )
    )
    return get_heat_info()
