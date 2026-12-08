"""Persisted schedule state: shuffled lineup, next-heat forecast, reshuffle, advance.

``dal/heat.py`` owns the heat document and the fixed-teams scheduler; this
module owns everything that is new with the shuffled mode and the forecast:

* the stored shuffled lineup (generated once per heat, never re-rolled on read),
* the next-heat forecast for BOTH modes, persisted on ``HeatState`` together
  with a fingerprint of its inputs (``forecast_key``) so it is recomputed only
  when something it depends on changed,
* admin reshuffle and promotion of the forecast when the heat advances.

Lineups and forecasts are produced at WRITE events (advance, set heat, reshuffle,
active toggle, tables / mode / reset, match and roster changes) through
``refresh_schedule``. ``GET /heat`` only falls back to generating when nothing is
persisted yet, and every schedule write re-reads the latest state and touches
only the fields it owns, so a poll cannot clobber a concurrent admin write apart from the
tiny window between that re-read and the upsert (closing it needs an etag-conditional replace).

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
from beerpong_api.dal.votes import clear_votes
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


def _same_slot(left: HeatState, right: HeatState) -> bool:
    """True when both states are the same heat of the same mode and phase."""
    return (left.mode, left.phase, left.current_heat) == (
        right.mode,
        right.phase,
        right.current_heat,
    )


def _persist_lineup(state: HeatState, schedule: shuffle.Schedule) -> HeatState:
    """Store a freshly drawn lineup without clobbering anything else.

    A guarded conditional write of ``stored_matchups`` / ``sitting_out`` / ``forecast_key``
    only: a concurrent cooldown, timer start or advance can neither be reverted by it nor
    lose this write silently. If the heat moved on, or another request already persisted a
    lineup, the persisted state wins and is returned unchanged.
    """
    from beerpong_api.dal.heat import _update_state_if  # pyright: ignore[reportPrivateUsage]

    def _guard(latest: HeatState) -> bool:
        if not _same_slot(latest, state) or latest.stored_matchups:
            return False
        return bool(schedule.matchups) or schedule.sitting_out != latest.sitting_out

    # A forecast stored before this draw assumed no lineup: drop it so it is recomputed.
    latest, _ = _update_state_if(
        _guard,
        lambda current: current.model_copy(
            update={
                "stored_matchups": schedule.matchups,
                "sitting_out": schedule.sitting_out,
                "forecast_key": None,
            }
        ),
    )
    return latest


def _persist_forecast(
    state: HeatState,
    next_matchups: list[HeatMatchup],
    next_sitting: list[str],
    key: str,
) -> HeatState:
    """Store a forecast computed from ``state`` onto the latest state (owned fields only).

    Skipped when the heat or its lineup changed since ``state`` was read: that
    forecast would describe a schedule that no longer exists. Written with the etag
    condition, so it cannot revert a cooldown, timer start or advance that landed
    between its read and its write.
    """
    from beerpong_api.dal.heat import _update_state_if  # pyright: ignore[reportPrivateUsage]

    def _guard(latest: HeatState) -> bool:
        return (
            _same_slot(latest, state)
            and latest.stored_matchups == state.stored_matchups
            and latest.forecast_key != key
        )

    latest, _ = _update_state_if(
        _guard,
        lambda current: current.model_copy(
            update={
                "next_matchups": next_matchups,
                "next_sitting_out": next_sitting,
                "forecast_key": key,
            }
        ),
    )
    return latest


def ensure_forecast(
    state: HeatState,
    *,
    players: list[Player] | None = None,
    matches: list[MatchResult] | None = None,
    only_if_missing: bool = False,
) -> HeatState:
    """Return ``state`` with a forecast that matches its current inputs.

    A forecast whose ``forecast_key`` still equals the live inputs is served
    as stored (so a refresh never re-rolls it). Otherwise it is recomputed and
    persisted. Shuffled bracket phases carry no forecast and write nothing. ``players`` /
    ``matches`` can be passed when the caller already loaded them. ``only_if_missing`` is
    the read-path fallback: it computes only when no forecast was ever stored.
    """
    if only_if_missing and state.forecast_key is not None:
        return state
    if state.mode == "shuffled" and state.phase != "regular":
        # The bracket transitions already cleared the forecast fields; writing an empty
        # forecast again per transition would be a pointless extra write.
        return state

    matches = list_matches() if matches is None else matches
    if state.mode == "shuffled":
        players = list_players() if players is None else players
        key = shuffle.inputs_key(state, players, matches)
    else:
        key = _fixed_inputs_key(state, matches)

    if state.forecast_key == key:
        return state

    next_matchups: list[HeatMatchup] = []
    next_sitting: list[str] = []
    if state.phase == "regular":
        if state.mode == "shuffled":
            schedule = shuffle.generate_forecast(state, players or [], matches)
            next_matchups, next_sitting = schedule.matchups, schedule.sitting_out
        else:
            next_matchups, next_sitting = _fixed_forecast(state, matches)

    return _persist_forecast(state, next_matchups, next_sitting, key)


def ensure_lineup(
    state: HeatState,
    players: list[Player],
    matches: list[MatchResult],
) -> HeatState:
    """Make sure a regular-phase shuffled heat has its stored lineup.

    Generated once and then read back verbatim. An empty lineup (fewer than 4
    active players) is retried so it fills once players join.
    """
    if state.mode != "shuffled" or state.phase != "regular" or state.stored_matchups:
        return state
    return _persist_lineup(state, shuffle.generate_lineup(state, players, matches))


def refresh_schedule(*, draw_lineup: bool = False) -> HeatState:
    """Bring the persisted lineup and forecast up to date (call after a write event).

    ``draw_lineup`` draws the current heat's lineup when none is stored; set it
    for events that start a heat (reset, mode switch). Roster and settings
    events leave an undrawn lineup alone so the roster can still grow before
    the first draw. Returns the latest state. Cheap when nothing changed: the
    forecast is only recomputed when the fingerprint of its inputs moved.
    """
    from beerpong_api.dal.heat import _get_heat_state  # pyright: ignore[reportPrivateUsage]

    state = _get_heat_state()
    players = list_players()
    matches = list_matches()
    if draw_lineup:
        state = ensure_lineup(state, players, matches)
    elif state.mode == "shuffled" and state.phase == "regular" and not state.stored_matchups:
        # The heat is not drawn yet: its forecast would be computed from an empty lineup and
        # be wrong once the draw happens. The first read / write that draws it forecasts too.
        return state
    return ensure_forecast(state, players=players, matches=matches)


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
    # What the view was built from, so callers do not read them a second time.
    players: list[Player]
    matches: list[MatchResult]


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


def _slot_match(mu: HeatMatchup, heat_matches: list[MatchResult]) -> MatchResult | None:
    """The recorded match played by exactly this lineup slot (same table, same players)."""
    return shuffle.oldest_match(
        match
        for match in heat_matches
        if match.table == mu.table
        and match.team1_player_ids == mu.team1_player_ids
        and match.team2_player_ids == mu.team2_player_ids
    )


def _sitting_out_ids(state: HeatState, players: list[Player]) -> list[str]:
    """Who is not seated in the current regular heat.

    The stored list is written when the lineup is drawn; an active player who joined
    (or was re-enabled) afterwards is not seated either, so they are listed as sitting out
    until the next heat. Knockout heats keep the stored (empty) list.
    """
    stored = list(state.sitting_out)
    if state.phase != "regular":
        return stored
    seated = {
        pid for mu in state.stored_matchups for pid in (*mu.team1_player_ids, *mu.team2_player_ids)
    }
    known = seated | set(stored)
    return stored + [p.id for p in players if p.active and p.id not in known]


def build_shuffled_view(state: HeatState) -> ShuffledView:
    """Resolve the shuffled heat for display: stored lineup, scores overlaid, forecast.

    Read-only once a lineup and forecast are persisted; generation here is only
    the fallback for an empty state (see ``ensure_lineup`` / ``ensure_forecast``).
    """
    players = list_players()
    matches = list_matches()

    state = ensure_lineup(state, players, matches)
    state = ensure_forecast(state, players=players, matches=matches, only_if_missing=True)

    # A recorded match is shown on a slot only when the same players played it;
    # anything else is shown as its own row, so a score never lands on strangers.
    heat_matches = [m for m in matches if m.heat == state.current_heat]
    used: set[str] = set()
    matchups: list[HeatMatchup] = []
    for mu in state.stored_matchups:
        match = _slot_match(mu, heat_matches)
        if match is not None:
            used.add(match.id)
        matchups.append(_overlay_result(mu, match))
    matchups.extend(_match_as_matchup(m) for m in heat_matches if m.id not in used)

    recorded = [name for mu in matchups if mu.recorded for name in (mu.team1_name, mu.team2_name)]
    pending = [
        name for mu in matchups if not mu.recorded for name in (mu.team1_name, mu.team2_name)
    ]
    sitting_ids = _sitting_out_ids(state, players)
    return ShuffledView(
        state=state,
        matchups=matchups,
        teams_recorded=sorted(recorded),
        teams_not_recorded=sorted(pending),
        sitting_out=shuffle.display_names(sitting_ids, players),
        sitting_out_player_ids=sitting_ids,
        next_sitting_out=shuffle.display_names(state.next_sitting_out, players),
        next_sitting_out_player_ids=list(state.next_sitting_out),
        players=players,
        matches=matches,
    )


def advance_shuffled_state(
    state: HeatState, players: list[Player], matches: list[MatchResult]
) -> HeatState:
    """The state one heat later (pure: nothing is persisted).

    The stored forecast is promoted unchanged when none of its inputs moved
    (same active players, tables, lineup and history) and every table of the
    finished heat has a score. Otherwise the next lineup is drawn fresh from
    the recorded history. The cooldown is cleared and the timer reset.
    """
    heat = state.current_heat

    scheduled_tables = {mu.table for mu in state.stored_matchups}
    finished = scheduled_tables <= shuffle.recorded_tables(matches, heat)
    promotable = (
        state.phase == "regular"
        and finished
        and not shuffle.recorded_tables(matches, heat + 1)
        and state.forecast_key == shuffle.inputs_key(state, players, matches)
    )

    if promotable:
        next_matchups = state.next_matchups
        next_sitting = state.next_sitting_out
    else:
        upcoming = state.model_copy(update={"current_heat": heat + 1})
        schedule = shuffle.generate_lineup(upcoming, players, matches)
        next_matchups, next_sitting = schedule.matchups, schedule.sitting_out

    return state.model_copy(
        update={
            "current_heat": heat + 1,
            "stored_matchups": next_matchups,
            "sitting_out": next_sitting,
            "heat_timer_started_at": None,
            "cooldown_ends_at": None,
            "cooldown_suppressed_heat": None,
            "next_matchups": [],
            "next_sitting_out": [],
            "forecast_key": None,
        }
    )


def advance_shuffled(state: HeatState) -> HeatState:
    """Move a shuffled tournament to the next heat and persist it (admin path)."""
    from beerpong_api.dal.heat import _save_heat_state  # pyright: ignore[reportPrivateUsage]

    advanced = advance_shuffled_state(state, list_players(), list_matches())
    _save_heat_state(advanced)
    return advanced


def reshuffle_current_heat() -> HeatInfo:
    """Redraw every table of the current shuffled heat (admin).

    Raises ``ValueError`` outside shuffled / regular play and
    ``ReshuffleBlockedError`` once any score exists for the heat.
    """
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        _update_state_if,  # pyright: ignore[reportPrivateUsage]
        get_heat_info,
    )

    state = _get_heat_state()
    if state.mode != "shuffled":
        raise ValueError("Reshuffle is only available in shuffled mode")
    if state.phase != "regular":
        raise ValueError("Reshuffle is not available once the knockout has started")

    blocked = ReshuffleBlockedError(
        "A score has already been recorded for this heat, so it can no longer be reshuffled"
    )
    matches = list_matches()
    if any(m.heat == state.current_heat for m in matches):
        raise blocked

    schedule = shuffle.generate_lineup(state, list_players(), matches, avoid=state.stored_matchups)

    def _guard(latest: HeatState) -> bool:
        # Re-checked at the write: a score that landed since the check above blocks it too.
        return _same_slot(latest, state) and not any(
            m.heat == latest.current_heat for m in list_matches()
        )

    _, applied = _update_state_if(
        _guard,
        lambda latest: latest.model_copy(
            update={"stored_matchups": schedule.matchups, "sitting_out": schedule.sitting_out}
        ),
        raise_on_conflict=True,
    )
    if not applied:
        if any(m.heat == state.current_heat for m in list_matches()):
            raise blocked
        raise ValueError("The heat changed while it was being reshuffled; try again")
    clear_votes()  # the seated players changed, so did who may vote
    refresh_schedule()
    return get_heat_info()
