"""Shuffled-mode 1v1 knockout: eligibility, bracket start, advance, completion, champion.

Fixed mode keeps its top-4 team knockout in ``dal/heat.py``; this module is the Shuffled
Teams counterpart. The bracket is single games between the top four players by the
per-player ranking (``compute_player_leaderboard``):

* Seeds: active players with an APPG, in ranking order, top four.
  SF1 = seed 1 vs seed 4, SF2 = seed 2 vs seed 3, then a single Final.
* One table: SF1, SF2 and the Final are three heats in sequence; the SF that is not on
  the table yet waits in ``HeatState.knockout_pending``. Two or more tables: both SFs
  share one heat (tables 1 and 2).
* Every 1v1 ``HeatMatchup`` carries exactly one player id per side and the players'
  display names as team names, so scoring (``dal/shuffle.validate_lineup``) and
  vote-to-start (``dal/heat_flow``) work on it unchanged. A 2-player heat needs both votes.
* The bracket is admin-driven: ``POST /heat/start-next`` advances it, there is no cooldown
  or auto-advance (both are regular-phase only). Votes are cleared at every transition.
* Recording the Final freezes the tournament, moves the phase to ``complete`` and fixes the
  champion.

Functions import ``dal.heat`` / ``dal.player_leaderboard`` lazily because ``dal.heat``
imports this module.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from beerpong_api.dal._normalize import normalize_name
from beerpong_api.dal.heat_flow import is_heat_finished
from beerpong_api.dal.matches import list_matches
from beerpong_api.dal.players import list_players
from beerpong_api.dal.votes import clear_votes
from beerpong_api.db.models import (
    HeatMatchup,
    HeatState,
    MatchResult,
    Player,
    PlayerLeaderboardEntry,
)

KNOCKOUT_PLAYERS = 4
# Two tables are enough to play both semi-finals at once.
SEMIFINAL_TABLES = 2

TIE_MESSAGE = "Knockout matches cannot end in a tie — play sudden death until someone scores."
ALREADY_STARTED_MESSAGE = "Knockout has already started"


@dataclass(frozen=True)
class KnockoutGate:
    """Whether the knockout can start now, why not, and a fairness warning."""

    allowed: bool
    reason: str | None = None
    warning: str | None = None
    seeds: list[PlayerLeaderboardEntry] = field(default_factory=list[PlayerLeaderboardEntry])


# ---------------------------------------------------------------------------
# Eligibility and seeding
# ---------------------------------------------------------------------------


def evaluate_gate(
    state: HeatState, players: list[Player], matches: list[MatchResult]
) -> KnockoutGate:
    """Gate for starting the knockout from ``state`` (regular phase only).

    Eligible players are active and have an APPG; they are seeded in ranking order and the
    top four play. There is deliberately no equal-games rule: unequal game counts among the
    active players only produce ``warning``.
    """
    from beerpong_api.dal.player_leaderboard import compute_player_leaderboard

    if state.phase != "regular":
        return KnockoutGate(allowed=False)

    board = compute_player_leaderboard(
        players=players, matches=matches, appg_min_games=state.appg_min_games
    )
    eligible = [e for e in board if e.active and e.appg is not None]
    games = [e.games for e in board if e.active]
    warning = None
    if games and min(games) != max(games):
        warning = (
            "Not every active player has played the same number of games "
            f"(from {min(games)} to {max(games)})."
        )
    if len(eligible) < KNOCKOUT_PLAYERS:
        reason = (
            f"Knockout needs at least {KNOCKOUT_PLAYERS} active players with an APPG, "
            f"but only {len(eligible)} qualify (an APPG needs {state.appg_min_games} games)."
        )
        return KnockoutGate(allowed=False, reason=reason, warning=warning)
    return KnockoutGate(allowed=True, warning=warning, seeds=eligible[:KNOCKOUT_PLAYERS])


def _one_v_one(first: tuple[str, str], second: tuple[str, str], table: int) -> HeatMatchup:
    """A single-game matchup of ``(player id, display name)`` pairs."""
    return HeatMatchup(
        team1_name=first[1],
        team2_name=second[1],
        table=table,
        team1_player_ids=[first[0]],
        team2_player_ids=[second[0]],
    )


def _bracket_reset() -> dict[str, object]:
    """State fields cleared whenever the bracket moves to a new heat."""
    return {
        "sitting_out": [],
        "next_matchups": [],
        "next_sitting_out": [],
        "forecast_key": None,
        "heat_timer_started_at": None,
        "cooldown_ends_at": None,
        "cooldown_suppressed_heat": None,
    }


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


def start_shuffled_knockout() -> None:
    """Seed the top four players and persist the semi-final heat (admin).

    Raises ``ValueError`` (HTTP 400) when the knockout already started or fewer than four
    active players have an APPG. The state write is conditional on the regular phase, so two
    concurrent starts cannot both seed.
    """
    from beerpong_api.dal.heat import (  # pyright: ignore[reportPrivateUsage]
        _get_heat_state,
        _update_state_if,
    )

    snapshot = _get_heat_state()
    if snapshot.phase != "regular":
        raise ValueError(ALREADY_STARTED_MESSAGE)
    gate = evaluate_gate(snapshot, list_players(), list_matches())
    if not gate.allowed:
        raise ValueError(gate.reason or "Knockout is not available")

    seeds = [(e.player_id, normalize_name(e.name)) for e in gate.seeds]

    def _update(latest: HeatState) -> HeatState:
        both_at_once = latest.tables >= SEMIFINAL_TABLES
        sf1 = _one_v_one(seeds[0], seeds[3], table=1)
        sf2 = _one_v_one(seeds[1], seeds[2], table=2 if both_at_once else 1)
        return latest.model_copy(
            update={
                **_bracket_reset(),
                "phase": "semifinals",
                "current_heat": latest.current_heat + 1,
                "knockout_seeds": [name for _, name in seeds],
                "knockout_seed_player_ids": [pid for pid, _ in seeds],
                "stored_matchups": [sf1, sf2] if both_at_once else [sf1],
                "knockout_pending": [] if both_at_once else [sf2],
            }
        )

    _, applied = _update_state_if(
        lambda latest: latest.mode == "shuffled" and latest.phase == "regular",
        _update,
        raise_on_conflict=True,
    )
    if not applied:
        raise ValueError(ALREADY_STARTED_MESSAGE)
    clear_votes()


# ---------------------------------------------------------------------------
# Advance
# ---------------------------------------------------------------------------


def _recorded_by_table(
    state: HeatState, matches: list[MatchResult]
) -> dict[int | None, MatchResult]:
    return {m.table: m for m in matches if m.heat == state.current_heat and m.phase == state.phase}


def _require_heat_decided(state: HeatState, matches: list[MatchResult]) -> None:
    """Every game of the current bracket heat must be recorded with a winner."""
    recorded = _recorded_by_table(state, matches)
    for mu in state.stored_matchups:
        match = recorded.get(mu.table)
        if match is None:
            if state.knockout_pending:
                raise ValueError("The Semi-final must be recorded before advancing to the next one")
            if len(state.stored_matchups) > 1:
                raise ValueError(
                    "Both Semi-final matches must be recorded before advancing to Finals"
                )
            raise ValueError("The Semi-final must be recorded before advancing to Finals")
        if match.team1_score == match.team2_score:
            raise ValueError(TIE_MESSAGE)


def _winner_id(match: MatchResult) -> str:
    """The winning player's id of a decided 1v1 match."""
    if match.team1_score == match.team2_score:
        raise ValueError(TIE_MESSAGE)
    side = (
        match.team1_player_ids if match.team1_score > match.team2_score else match.team2_player_ids
    )
    return side[0]


def _semifinal_winner(matches: list[MatchResult], first: str, second: str) -> str:
    """Winner (player id) of the recorded semi-final between ``first`` and ``second``."""
    pair = {first, second}
    for match in matches:
        if (
            match.phase == "semifinals"
            and {*match.team1_player_ids, *match.team2_player_ids} == pair
        ):
            return _winner_id(match)
    raise ValueError("Both Semi-final matches must be recorded before advancing to Finals")


def _final_matchup(state: HeatState, matches: list[MatchResult]) -> HeatMatchup:
    seed_ids = state.knockout_seed_player_ids
    if len(seed_ids) != KNOCKOUT_PLAYERS:
        raise ValueError("Semi-final matchups are missing — cannot advance to Finals")
    names = dict(zip(seed_ids, state.knockout_seeds, strict=True))
    winner1 = _semifinal_winner(matches, seed_ids[0], seed_ids[3])
    winner2 = _semifinal_winner(matches, seed_ids[1], seed_ids[2])
    return _one_v_one((winner1, names[winner1]), (winner2, names[winner2]), table=1)


def advance_shuffled_knockout(state: HeatState) -> None:
    """Move the shuffled bracket on from a decided semi-final heat (admin).

    With one table the first semi-final hands over to the second; after the last
    semi-final the Final is set up from both winners. Raises ``ValueError`` (HTTP 400) when a
    game of the heat is missing or tied, or when the bracket moved on in the meantime.
    """
    from beerpong_api.dal.heat import _update_state_if  # pyright: ignore[reportPrivateUsage]

    matches = list_matches()
    _require_heat_decided(state, matches)
    if state.knockout_pending:
        update: dict[str, object] = {
            "stored_matchups": list(state.knockout_pending),
            "knockout_pending": [],
        }
    else:
        update = {
            "phase": "finals",
            "stored_matchups": [_final_matchup(state, matches)],
        }

    _, applied = _update_state_if(
        lambda latest: (
            latest.mode == "shuffled"
            and latest.phase == state.phase
            and latest.current_heat == state.current_heat
        ),
        lambda latest: latest.model_copy(
            update={**_bracket_reset(), **update, "current_heat": latest.current_heat + 1}
        ),
        raise_on_conflict=True,
    )
    if not applied:
        raise ValueError("The bracket has already moved on. Reload the page.")
    clear_votes()


# ---------------------------------------------------------------------------
# Completion and champion
# ---------------------------------------------------------------------------


def complete_if_final_recorded(*, raise_on_conflict: bool) -> bool:
    """Freeze the tournament and set phase ``complete`` once the Final is recorded.

    Idempotent and guarded: applies only while the same Final heat is current and still
    scored. Called after the Final is scored and, as a self-heal for a lost write, from the
    ``GET /heat`` poll (``raise_on_conflict=False`` there). Returns True when this call did it.
    """
    from beerpong_api.dal.heat import (  # pyright: ignore[reportPrivateUsage]
        _get_heat_state,
        _update_state_if,
    )

    snapshot = _get_heat_state()
    if snapshot.mode != "shuffled" or snapshot.phase != "finals":
        return False
    if not is_heat_finished(snapshot, list_matches()):
        return False
    expected_heat = snapshot.current_heat

    _, applied = _update_state_if(
        lambda latest: (
            latest.mode == "shuffled"
            and latest.phase == "finals"
            and latest.current_heat == expected_heat
            and is_heat_finished(latest, list_matches())
        ),
        lambda latest: latest.model_copy(update={"phase": "complete", "frozen": True}),
        raise_on_conflict=raise_on_conflict,
    )
    return applied


def champion_of(matchups: list[HeatMatchup]) -> tuple[str, str] | None:
    """``(display name, player id)`` of the winner of the recorded 1v1 Final, if any."""
    for mu in matchups:
        if not mu.recorded or mu.team1_score is None or mu.team2_score is None:
            continue
        if len(mu.team1_player_ids) != 1 or len(mu.team2_player_ids) != 1:
            continue
        if mu.team1_score > mu.team2_score:
            return mu.team1_name, mu.team1_player_ids[0]
        if mu.team2_score > mu.team1_score:
            return mu.team2_name, mu.team2_player_ids[0]
    return None
