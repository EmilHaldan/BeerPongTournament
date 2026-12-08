"""DAL functions for heat management.

Handles tracking the current heat number and generating matchups.
Phase 1 (cycle 1): round-robin via circle method so every team plays every other.
Phase 2+ (cycle 2+): score-seeded round-robin for competitive matchmaking.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable

from azure.core import MatchConditions
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,  # pyright: ignore[reportMissingImports]
)

from beerpong_api.dal import knockout, shuffle
from beerpong_api.dal.heat_flow import (
    auto_advance_if_due,
    is_heat_finished,
    timer_start_iso,
    votes_view,
)
from beerpong_api.dal.heat_schedule import (
    advance_shuffled,
    build_shuffled_view,
    ensure_forecast,
    refresh_schedule,
)
from beerpong_api.dal.leaderboard import compute_leaderboard
from beerpong_api.dal.matches import list_matches, reset_matches
from beerpong_api.dal.players import list_players
from beerpong_api.dal.teams import get_active_team_names
from beerpong_api.dal.votes import clear_votes
from beerpong_api.db.client import get_state_container
from beerpong_api.db.models import (
    DEFAULT_APPG_MIN_GAMES,
    DEFAULT_MAX_CUPS,
    DEFAULT_TABLES_BY_MODE,
    DEFAULT_TIMER_SECONDS,
    DEFAULT_VOTE_THRESHOLD_PCT,
    KNOCKOUT_TIE_MESSAGE,
    TOURNAMENT_MODES,
    HeatInfo,
    HeatMatchup,
    HeatState,
    KnockoutRound,
    LeaderboardEntry,
    MatchResult,
    TournamentMode,
)

logger = logging.getLogger(__name__)

_STATE_WRITE_ATTEMPTS = 3


class HeatStateConflictError(Exception):
    """A guarded heat-state write lost the etag race on every attempt (HTTP 503, retry)."""


def _get_heat_state_versioned() -> tuple[HeatState, str | None]:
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


def _get_heat_state() -> HeatState:
    """Load the current heat state from the DB, or return defaults."""
    return _get_heat_state_versioned()[0]


def _save_heat_state(state: HeatState) -> None:
    """Persist the heat state document."""
    container = get_state_container()
    doc = state.model_dump(by_alias=True)
    container.upsert_item(doc)


def _save_heat_state_if_unchanged(state: HeatState, etag: str | None) -> bool:
    """Persist ``state`` only if the stored document still carries ``etag``.

    Returns False when someone else wrote in between (Cosmos answers 412). Without
    an etag (a container that reports none, or no document yet) this is a plain upsert.
    """
    if etag is None:
        _save_heat_state(state)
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


def _update_state_if(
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
        state, etag = _get_heat_state_versioned()
        if not guard(state):
            return state, False
        updated = update(state)
        if _save_heat_state_if_unchanged(updated, etag):
            return updated, True
    logger.warning("Heat state write lost the race %d times; giving up", _STATE_WRITE_ATTEMPTS)
    if raise_on_conflict:
        raise HeatStateConflictError("Heat state is busy; retry the request")
    return _get_heat_state(), False


def _set_state_fields(**fields: object) -> None:
    """Write only ``fields`` of the latest heat state (admin settings; etag-guarded)."""
    _update_state_if(
        lambda _state: True,
        lambda latest: latest.model_copy(update=fields),
        raise_on_conflict=True,
    )


def _finish_write(*, draw_lineup: bool = False) -> HeatInfo:
    """After a write event: persist the lineup / forecast it invalidated, return the view."""
    refresh_schedule(draw_lineup=draw_lineup)
    return get_heat_info()


def get_current_heat() -> int:
    """Return the current heat number."""
    return _get_heat_state().current_heat


def get_mode() -> TournamentMode:
    """Return the current tournament mode (``shuffled`` for a fresh state)."""
    return _get_heat_state().mode


_BYE = "__BYE__"


def _circle_method_round(teams: list[str], round_index: int) -> list[tuple[str, str]]:
    """Generate pairings for one round using the circle (polygon) method.

    Fix teams[0] in place, rotate the rest by round_index positions,
    then pair outside-in.  Returns pairs as (team_a, team_b) tuples.
    """
    n = len(teams)
    if n < 2:
        return []

    fixed = teams[0]
    rotating = teams[1:]
    # Rotate left by round_index positions
    r = round_index % len(rotating)
    rotated = rotating[r:] + rotating[:r]

    ordered = [fixed] + rotated
    pairs: list[tuple[str, str]] = []
    for i in range(n // 2):
        pairs.append((ordered[i], ordered[n - 1 - i]))
    return pairs


def _compute_round_robin_state(
    team_names: list[str],
    matches: list[MatchResult] | None = None,
) -> tuple[int, set[tuple[str, str]], set[tuple[str, str]]]:
    """Derive the current round-robin cycle and which pairs have been played.

    Returns (cycle_number, pairs_played_this_cycle, all_possible_pairs).
    Cycle is 1-indexed.  A cycle is complete when every possible pair has
    played at least ``cycle`` times.
    """
    matches = list_matches() if matches is None else matches
    all_possible: set[tuple[str, str]] = set()
    for i, t1 in enumerate(team_names):
        for t2 in team_names[i + 1 :]:
            all_possible.add(tuple(sorted([t1, t2])))  # pyright: ignore[reportArgumentType]

    if not all_possible:
        return (1, set(), all_possible)

    pair_counts: dict[tuple[str, str], int] = defaultdict(int)
    for m in matches:
        pair: tuple[str, str] = tuple(sorted([m.team1_name, m.team2_name]))  # pyright: ignore[reportAssignmentType]
        if pair in all_possible:
            pair_counts[pair] += 1

    min_count = min((pair_counts.get(p, 0) for p in all_possible), default=0)
    cycle = min_count + 1

    played_this_cycle = {p for p in all_possible if pair_counts.get(p, 0) >= cycle}
    return (cycle, played_this_cycle, all_possible)


def generate_matchups(
    last_heat: bool = False, matches: list[MatchResult] | None = None
) -> tuple[list[HeatMatchup], list[str]]:
    """Generate matchups for the next round and a sit-out list.

    Two scheduling paths are supported:

    * Round-robin (default): circle method with cycle detection. Used when
      the tables count permits every team to play and ``last_heat`` is False.
      Cycle 1 uses alphabetical seeding; cycle 2+ uses standings-seeded
      ordering for competitive matchmaking.
    * Games-balance: triggered when EITHER the table count cannot fit all
      teams (``tables * 2 < teams_count``) OR the caller passes
      ``last_heat=True``. Teams are sorted ascending by
      ``(total_matches, total_score)`` so those with the fewest games (or
      lowest scores as the tiebreaker) get priority to play. The remaining
      tail sits this heat out.

    Returns a tuple ``(matchups, sitting_out)`` where ``sitting_out`` is the
    list of team names that should not play this heat (sorted alphabetically).

    ``matches`` overrides the stored match history (used by the next-heat
    forecast dry run); by default every stored match counts.
    """
    leaderboard = compute_leaderboard(matches)
    all_team_names = sorted(get_active_team_names())
    n = len(all_team_names)

    if n < 2:
        return ([], [])

    # Build score map for point display
    score_map: dict[str, int] = {}
    for entry in leaderboard:
        score_map[entry.team_name] = entry.total_score
    for name in all_team_names:
        if name not in score_map:
            score_map[name] = 0

    tables = _get_heat_state().tables
    constrained = tables * 2 < n
    # An odd team count means one team must sit out every heat. Round-robin's
    # BYE padding silently drops a team without reporting it, so route odd
    # counts through the balance path which tracks the sitter explicitly.
    odd = n % 2 == 1

    if last_heat:
        return _generate_balance_matchups(
            all_team_names, leaderboard, score_map, tables, wrap_up=True
        )
    if constrained or odd:
        return _generate_balance_matchups(all_team_names, leaderboard, score_map, tables)

    return (_generate_round_robin_matchups(all_team_names, leaderboard, score_map, matches), [])


def _generate_round_robin_matchups(
    all_team_names: list[str],
    leaderboard: list[LeaderboardEntry],
    score_map: dict[str, int],
    matches: list[MatchResult] | None = None,
) -> list[HeatMatchup]:
    """Pure round-robin pairings via the circle method, with cycle detection."""
    cycle, played_this_cycle, all_possible = _compute_round_robin_state(all_team_names, matches)
    remaining = all_possible - played_this_cycle

    if not remaining:
        # All pairs played this cycle — start a fresh cycle
        cycle += 1
        played_this_cycle = set()
        remaining = all_possible

    # Choose team ordering based on cycle
    if cycle == 1:
        teams = list(all_team_names)
    else:
        win_map: dict[str, tuple[int, int]] = {}
        for entry in leaderboard:
            win_map[entry.team_name] = (entry.total_wins, entry.total_score)
        teams = sorted(
            all_team_names,
            key=lambda t: win_map.get(t, (0, 0)),
            reverse=True,
        )

    # Pad for odd count
    padded = list(teams)
    if len(padded) % 2 == 1:
        padded.append(_BYE)

    n_rounds = len(padded) - 1

    # Try each circle-method round to find one whose pairs are all unplayed
    for round_offset in range(n_rounds):
        pairs = _circle_method_round(padded, round_offset)
        real_pairs = [(a, b) for a, b in pairs if a != _BYE and b != _BYE]
        pair_keys = {tuple(sorted([a, b])) for a, b in real_pairs}  # pyright: ignore[reportArgumentType]
        if pair_keys and pair_keys.issubset(remaining):
            return _pairs_to_matchups(real_pairs, score_map)

    # Fallback: greedily pick unplayed pairs
    return _greedy_matchups(all_team_names, remaining, score_map)


def _generate_balance_matchups(
    all_team_names: list[str],
    leaderboard: list[LeaderboardEntry],
    score_map: dict[str, int],
    tables: int,
    wrap_up: bool = False,
) -> tuple[list[HeatMatchup], list[str]]:
    """Pick a subset of teams and pair them.

    Two modes:

    * Normal balance (``wrap_up=False``): teams sorted by
      ``(total_matches, total_score)`` ascending; first ``playing_count``
      teams play, the rest sit.
    * Wrap-up (``wrap_up=True``): only teams at the GLOBAL minimum match
      count play this heat; every team above the minimum sits. Caller
      is responsible for checking feasibility (``teams_at_min`` even and
      ``<= 2 * tables``) — see ``_compute_match_equality``.
    """
    n = len(all_team_names)
    games_this_heat = min(tables, n // 2)
    playing_count = 2 * games_this_heat

    # (total_matches, total_score) lookup – missing entries default to (0, 0)
    stats: dict[str, tuple[int, int]] = {
        e.team_name: (e.total_matches, e.total_score) for e in leaderboard
    }
    for name in all_team_names:
        stats.setdefault(name, (0, 0))

    if wrap_up:
        min_matches = min(stats[t][0] for t in all_team_names)
        at_min = [t for t in all_team_names if stats[t][0] == min_matches]
        # Stable priority order within the at-min subset (low score first,
        # then alphabetical) so pairings stay deterministic.
        at_min.sort(key=lambda t: (stats[t][1], t))
        cap = min(len(at_min), 2 * tables)
        # Ensure even count — trim odd trailing entry. Frontend gating keeps
        # this from happening in practice, but belt + braces.
        cap -= cap % 2
        playing = at_min[:cap]
        sitting = sorted(t for t in all_team_names if t not in set(playing))
    else:
        # Ascending: fewest matches first, lowest score as tiebreaker.
        # Alphabetical name as the final stable tiebreaker for deterministic output.
        sorted_by_priority = sorted(
            all_team_names,
            key=lambda t: (stats[t][0], stats[t][1], t),
        )

        playing = sorted_by_priority[:playing_count]
        sitting = sorted(sorted_by_priority[playing_count:])

    # Use the standings-sorted order (priority order) within the selected
    # subset as input to the circle method – preserves the "mix" intent.
    matchups = _circle_method_pairings(playing, score_map)
    return (matchups, sitting)


def _circle_method_pairings(teams: list[str], score_map: dict[str, int]) -> list[HeatMatchup]:
    """Run a single circle-method round on the given (already-ordered) teams.

    Pads with a BYE for odd counts so callers don't need to special-case.
    Returns the resulting matchups, dropping any pair that involved the BYE.
    """
    if len(teams) < 2:
        return []
    padded = list(teams)
    if len(padded) % 2 == 1:
        padded.append(_BYE)
    pairs = _circle_method_round(padded, 0)
    real_pairs = [(a, b) for a, b in pairs if a != _BYE and b != _BYE]
    return _pairs_to_matchups(real_pairs, score_map)


def _pairs_to_matchups(
    pairs: list[tuple[str, str]], score_map: dict[str, int]
) -> list[HeatMatchup]:
    """Convert a list of (team1, team2) pairs into HeatMatchup objects."""
    return [
        HeatMatchup(
            team1_name=t1,
            team2_name=t2,
            team1_points=score_map.get(t1, 0),
            team2_points=score_map.get(t2, 0),
        )
        for t1, t2 in pairs
    ]


def _greedy_matchups(
    team_names: list[str],
    remaining: set[tuple[str, str]],
    score_map: dict[str, int],
) -> list[HeatMatchup]:
    """Greedily pair teams from unplayed pairs when no clean round exists."""
    used: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for pair in sorted(remaining):
        t1, t2 = pair
        if t1 not in used and t2 not in used:
            pairs.append((t1, t2))
            used.update([t1, t2])
    return _pairs_to_matchups(pairs, score_map)


def _get_heat_matches(heat_number: int) -> dict[tuple[str, str], tuple[int, int]]:
    """Return a dict mapping (team1, team2) -> (score1, score2) for the given heat.

    Keys are ordered so the lower-alpha team is first, to allow matching
    regardless of which side each team was on when the match was recorded.
    """
    matches = list_matches()
    result: dict[tuple[str, str], tuple[int, int]] = {}
    for m in matches:
        if m.heat != heat_number:
            continue
        key = tuple(sorted([m.team1_name, m.team2_name]))
        # Store scores in the order matching the sorted key
        if m.team1_name <= m.team2_name:
            result[key] = (m.team1_score, m.team2_score)  # pyright: ignore[reportArgumentType]
        else:
            result[key] = (m.team2_score, m.team1_score)  # pyright: ignore[reportArgumentType]
    return result


def _make_heat_info(
    state: HeatState,
    *,
    matchups: list[HeatMatchup],
    teams_recorded: list[str],
    teams_not_recorded: list[str],
    teams_sitting_out: list[str],
    wrap_up_allowed: bool = False,
    knockout_allowed: bool = False,
    sitting_out_player_ids: list[str] | None = None,
    next_sitting_out: list[str] | None = None,
    next_sitting_out_player_ids: list[str] | None = None,
    next_matchups: list[HeatMatchup] | None = None,
    knockout_warning: str | None = None,
    knockout_blocked_reason: str | None = None,
    champion: tuple[str, str] | None = None,
    knockout_round: KnockoutRound | None = None,
    next_knockout_round: KnockoutRound | None = None,
) -> HeatInfo:
    """Assemble the API view; the single place the shared HeatInfo fields are set."""
    votes, votes_required = votes_view(state)
    return HeatInfo(
        current_heat=state.current_heat,
        matchups=matchups,
        teams_recorded=teams_recorded,
        teams_not_recorded=teams_not_recorded,
        teams_sitting_out=teams_sitting_out,
        timer_duration=state.timer_duration,
        timer_started_at=state.heat_timer_started_at,
        tables=state.tables,
        max_cups=state.max_cups,
        mode=state.mode,
        appg_min_games=state.appg_min_games,
        vote_threshold_pct=state.vote_threshold_pct,
        phase=state.phase,
        knockout_seeds=list(state.knockout_seeds),
        knockout_seed_player_ids=list(state.knockout_seed_player_ids),
        frozen=state.frozen,
        wrap_up_allowed=wrap_up_allowed,
        knockout_allowed=knockout_allowed,
        knockout_blocked_reason=knockout_blocked_reason,
        sitting_out_player_ids=sitting_out_player_ids or [],
        next_matchups=list(state.next_matchups if next_matchups is None else next_matchups),
        next_sitting_out=(
            list(state.next_sitting_out) if next_sitting_out is None else next_sitting_out
        ),
        next_sitting_out_player_ids=next_sitting_out_player_ids or [],
        cooldown_ends_at=state.cooldown_ends_at,
        votes=votes,
        votes_required=votes_required,
        knockout_warning=knockout_warning,
        champion=champion[0] if champion else None,
        champion_player_id=champion[1] if champion else None,
        knockout_round=knockout_round,
        next_knockout_round=next_knockout_round,
    )


def get_heat_info() -> HeatInfo:
    """Return the current heat number, matchups with recorded status, and sit-outs.

    Both modes also carry the persisted next-heat forecast. Shuffled mode reads
    the stored per-table lineup (generated once, never re-rolled); fixed mode
    uses the team scheduler below. Lineup and forecast are written at write
    events; this read only generates them when nothing is persisted yet.

    Shuffled mode also reports the 1v1 knockout: the start gate (``knockout_allowed``,
    ``knockout_blocked_reason``, ``knockout_warning``), in a knockout phase the semi-final
    still waiting for its own heat as ``next_matchups``, and the ``champion`` once complete.
    """
    state = _get_heat_state()
    if state.mode == "shuffled":
        view = build_shuffled_view(state)
        gate = knockout.evaluate_gate(view.state, view.players, view.matches)
        in_bracket = view.state.phase != "regular"
        current_round, next_round = knockout.bracket_rounds(view.state)
        return _make_heat_info(
            view.state,
            matchups=view.matchups,
            teams_recorded=view.teams_recorded,
            teams_not_recorded=view.teams_not_recorded,
            teams_sitting_out=view.sitting_out,
            knockout_allowed=gate.allowed,
            sitting_out_player_ids=view.sitting_out_player_ids,
            next_sitting_out=view.next_sitting_out,
            next_sitting_out_player_ids=view.next_sitting_out_player_ids,
            next_matchups=list(view.state.knockout_pending) if in_bracket else None,
            knockout_warning=gate.warning,
            knockout_blocked_reason=gate.reason,
            knockout_round=current_round,
            next_knockout_round=next_round,
            champion=(
                knockout.champion_of(view.matchups) if view.state.phase == "complete" else None
            ),
        )
    return _get_fixed_heat_info(state)


def poll_heat_info() -> HeatInfo:
    """``GET /heat``: the heat view, advancing a shuffled heat whose cooldown has passed.

    The only read that may write. ``auto_advance_if_due`` is a guarded conditional
    write, so any number of clients polling at once advance the heat exactly once. It also
    finishes a knockout whose recorded Final lost its completing write.
    """
    snapshot = _get_heat_state()  # one read shared by both self-healing steps
    auto_advance_if_due(snapshot)
    knockout.complete_if_final_recorded(raise_on_conflict=False, snapshot=snapshot)
    return get_heat_info()


def _get_fixed_heat_info(state: HeatState) -> HeatInfo:
    """Fixed-teams view of the current heat.

    Recorded matches for the heat always take priority. If stored matchup
    pairings have gone stale (e.g. heat was set back after results changed
    the standings), recorded matches are still shown correctly without
    duplicating teams.
    """
    current = state.current_heat
    heat_matches = _get_heat_matches(current)

    # Build current score lookup for point display
    leaderboard = compute_leaderboard()
    score_map: dict[str, int] = {e.team_name: e.total_score for e in leaderboard}

    # Precompute which teams appear in any recorded match for fast lookup
    teams_in_recorded: set[str] = set()
    for key in heat_matches:
        teams_in_recorded.update(key)

    teams_recorded: list[str] = []
    teams_not_recorded: list[str] = []
    enriched: list[HeatMatchup] = []
    handled_teams: set[str] = set()

    # --- Use stored matchups or generate new ones ---
    # In knockout phases matchups are only ever produced by start_knockout
    # and advance_heat; never regenerate them from the regular scheduler.
    if state.stored_matchups:
        base_matchups = state.stored_matchups
        stored_sitting_out = list(state.sitting_out)
    elif state.phase in {"semifinals", "finals", "complete"}:
        base_matchups = []
        stored_sitting_out = []
    else:
        base_matchups, stored_sitting_out = generate_matchups()
        state.stored_matchups = base_matchups
        state.sitting_out = stored_sitting_out
        # A forecast computed before the lineup existed assumed nothing was scheduled.
        state.forecast_key = None
        _save_heat_state(state)

    # --- Pass 1: process stored matchups in order (preserving table numbers) ---
    for mu in base_matchups:
        if mu.team1_name in handled_teams or mu.team2_name in handled_teams:
            continue

        key: tuple[str, str] = tuple(sorted([mu.team1_name, mu.team2_name]))  # pyright: ignore[reportAssignmentType]

        if key in heat_matches:
            # Stored matchup directly matches a recorded match
            handled_teams.update([mu.team1_name, mu.team2_name])
            if mu.team1_name <= mu.team2_name:
                s1, s2 = heat_matches[key]
            else:
                s2, s1 = heat_matches[key]

            winner = None
            if s1 > s2:
                winner = mu.team1_name
            elif s2 > s1:
                winner = mu.team2_name

            enriched.append(
                HeatMatchup(
                    team1_name=mu.team1_name,
                    team2_name=mu.team2_name,
                    team1_points=score_map.get(mu.team1_name, 0),
                    team2_points=score_map.get(mu.team2_name, 0),
                    team1_score=s1,
                    team2_score=s2,
                    recorded=True,
                    winner=winner,
                    table=mu.table,
                    team1_player_ids=list(mu.team1_player_ids),
                    team2_player_ids=list(mu.team2_player_ids),
                )
            )
            teams_recorded.extend([mu.team1_name, mu.team2_name])
        else:
            # If either team already played a different opponent, skip this
            # stale matchup — the actual recorded match is added in pass 2.
            if mu.team1_name in teams_in_recorded or mu.team2_name in teams_in_recorded:
                continue
            # Neither team has played yet — pending matchup
            handled_teams.update([mu.team1_name, mu.team2_name])
            enriched.append(
                HeatMatchup(
                    team1_name=mu.team1_name,
                    team2_name=mu.team2_name,
                    team1_points=score_map.get(mu.team1_name, 0),
                    team2_points=score_map.get(mu.team2_name, 0),
                    team1_score=None,
                    team2_score=None,
                    recorded=False,
                    winner=None,
                    table=mu.table,
                    team1_player_ids=list(mu.team1_player_ids),
                    team2_player_ids=list(mu.team2_player_ids),
                )
            )
            teams_not_recorded.extend([mu.team1_name, mu.team2_name])

    # --- Pass 2: add recorded matches not covered by stored matchups ---
    for key, (s1, s2) in heat_matches.items():
        t1, t2 = key  # alphabetically sorted
        if t1 in handled_teams and t2 in handled_teams:
            continue
        handled_teams.update([t1, t2])

        winner = None
        if s1 > s2:
            winner = t1
        elif s2 > s1:
            winner = t2

        enriched.append(
            HeatMatchup(
                team1_name=t1,
                team2_name=t2,
                team1_points=score_map.get(t1, 0),
                team2_points=score_map.get(t2, 0),
                team1_score=s1,
                team2_score=s2,
                recorded=True,
                winner=winner,
            )
        )
        teams_recorded.extend([t1, t2])

    # Teams that are listed as sitting out but actually have a recorded match
    # for this heat should drop off the display — recorded matches win.
    teams_sitting_out = sorted(t for t in stored_sitting_out if t not in teams_in_recorded)

    # Wrap-up / knockout feasibility gates. Computed from the live leaderboard
    # so the UI can grey out the buttons without a second fetch.
    wrap_up_allowed, knockout_allowed = _compute_phase_gates(
        get_active_team_names(), leaderboard, state.tables, state.phase
    )

    return _make_heat_info(
        ensure_forecast(state, only_if_missing=True),
        matchups=enriched,
        teams_recorded=sorted(teams_recorded),
        teams_not_recorded=sorted(teams_not_recorded),
        teams_sitting_out=teams_sitting_out,
        wrap_up_allowed=wrap_up_allowed,
        knockout_allowed=knockout_allowed,
    )


def _compute_phase_gates(
    active_teams: list[str],
    leaderboard: list[LeaderboardEntry],
    tables: int,
    phase: str,
) -> tuple[bool, bool]:
    """Compute ``(wrap_up_allowed, knockout_allowed)`` from the leaderboard.

    * ``wrap_up_allowed`` — the count of teams at the minimum match total is
      even and fits within ``2 * tables`` (so the single wrap-up heat can
      fully equalise everyone's match counts). Always False outside the
      regular phase.
    * ``knockout_allowed`` — every eligible team has played exactly the same
      number of matches AND there are at least 4 teams. Always False outside
      the regular phase.
    """
    if phase != "regular" or len(active_teams) < 2:
        return (False, False)

    match_counts = {e.team_name: e.total_matches for e in leaderboard}
    counts = [match_counts.get(name, 0) for name in active_teams]
    min_count = min(counts)
    teams_at_min = sum(1 for c in counts if c == min_count)
    all_equal = min(counts) == max(counts)

    wrap_up_allowed = not all_equal and teams_at_min % 2 == 0 and teams_at_min <= 2 * tables
    knockout_allowed = all_equal and len(active_teams) >= 4
    return (wrap_up_allowed, knockout_allowed)


def advance_heat(last_heat: bool = False) -> HeatInfo:
    """Increment the heat counter and return the new heat info.

    Passing ``last_heat=True`` forces the games-balance scheduler path so
    teams with the fewest matches get priority even when tables would
    otherwise permit a full round-robin slate.

    In knockout phases this instead drives bracket progression:

    * ``phase == "semifinals"`` — both SF matches must be recorded and
      have a decisive winner; the two winners become the Finals matchup.
    * ``phase == "finals"`` or ``"complete"`` — rejected with
      ``ValueError`` (bracket already at the last stage).
    """
    state = _get_heat_state()

    if state.phase == "semifinals":
        if state.mode == "shuffled":
            knockout.advance_shuffled_knockout(state)
            return _finish_write()
        return _advance_to_finals(state)
    if state.phase in {"finals", "complete"}:
        raise ValueError("Tournament bracket is already at the final stage")

    if state.mode == "shuffled":
        # Promotes the stored forecast when its inputs are unchanged (see heat_schedule).
        advance_shuffled(state)
        clear_votes()
        return _finish_write(draw_lineup=True)

    state.current_heat += 1
    matchups, sitting = generate_matchups(last_heat=last_heat)
    state.stored_matchups = matchups
    state.sitting_out = sitting
    state.heat_timer_started_at = None
    _save_heat_state(state)
    return _finish_write()


def _advance_to_finals(state: HeatState) -> HeatInfo:
    """Compute the Finals matchup from the recorded Semi-final scores."""
    sf_heat = state.current_heat
    sf_matches = _get_heat_matches(sf_heat)

    # The two SF pairings were persisted at start_knockout. Require both
    # recorded with a decisive winner before allowing advancement.
    if len(state.stored_matchups) != 2:
        raise ValueError("Semi-final matchups are missing — cannot advance to Finals")

    winners: list[str] = []
    for mu in state.stored_matchups:
        key: tuple[str, str] = tuple(sorted([mu.team1_name, mu.team2_name]))  # pyright: ignore[reportAssignmentType]
        if key not in sf_matches:
            raise ValueError("Both Semi-final matches must be recorded before advancing to Finals")
        s1, s2 = sf_matches[key]
        if s1 == s2:
            raise ValueError(KNOCKOUT_TIE_MESSAGE)
        t1, t2 = key  # already alphabetically sorted
        winners.append(t1 if s1 > s2 else t2)

    state.current_heat += 1
    state.phase = "finals"
    state.stored_matchups = [
        HeatMatchup(
            team1_name=winners[0],
            team2_name=winners[1],
            team1_points=0,
            team2_points=0,
        )
    ]
    state.sitting_out = []
    state.heat_timer_started_at = None
    state.cooldown_ends_at = None
    _save_heat_state(state)
    clear_votes()
    return _finish_write()


def start_knockout() -> HeatInfo:
    """Begin the top-4 single-elimination bracket.

    Seeds the top-4 teams by ``(total_score desc, wins desc, name asc)``
    and produces the two Semi-final matchups: seed 1 vs seed 4, seed 2
    vs seed 3. Bumps the heat counter so the bracket heats key
    distinctly for the duplicate-match check.

    Raises ``ValueError`` when:

    * the tournament is not in the ``regular`` phase;
    * fewer than four teams are eligible (a team is eligible only if it
      has at least one member);
    * eligible teams have not all played the same number of matches
      (seeding would be unfair otherwise).

    Shuffled mode seeds the top four players instead (``dal/knockout.py``): at least four
    active players with an APPG, no equal-games rule.
    """
    state = _get_heat_state()
    if state.mode == "shuffled":
        knockout.start_shuffled_knockout()
        return _finish_write()
    if state.phase != "regular":
        raise ValueError("Knockout has already started")

    # Eligible teams: registered AND with at least one member.
    from beerpong_api.dal.teams import list_teams

    eligible = {t.name for t in list_teams() if t.member_ids}
    if len(eligible) < 4:
        raise ValueError("Knockout requires at least 4 teams with members")

    leaderboard = compute_leaderboard()

    # Fairness gate: every eligible team must have played exactly the same
    # number of regular-phase matches before we enter the bracket. Teams
    # with no entry on the leaderboard default to 0 matches (never played).
    match_counts = {e.team_name: e.total_matches for e in leaderboard}
    counts = [match_counts.get(name, 0) for name in eligible]
    if min(counts) != max(counts):
        raise ValueError("Knockout requires every team to have played the same number of matches")
    lb_by_name: dict[str, LeaderboardEntry] = {e.team_name: e for e in leaderboard}

    # Everybody eligible — leaderboard entries are only present for teams
    # that have actually played; fall back to zeroes for the rest so the
    # seeding is deterministic even when a team hasn't played yet.
    def _seed_key(name: str) -> tuple[int, int, str]:
        entry = lb_by_name.get(name)
        total_score = entry.total_score if entry else 0
        total_wins = entry.total_wins if entry else 0
        # Sort: score desc, wins desc, name asc — invert via negation so
        # a single ascending sort works cleanly.
        return (-total_score, -total_wins, name)

    seeded = sorted(eligible, key=_seed_key)
    top4 = seeded[:4]

    state.knockout_seeds = list(top4)
    state.phase = "semifinals"
    state.current_heat += 1
    state.stored_matchups = [
        HeatMatchup(
            team1_name=top4[0],
            team2_name=top4[3],
            team1_points=0,
            team2_points=0,
        ),
        HeatMatchup(
            team1_name=top4[1],
            team2_name=top4[2],
            team1_points=0,
            team2_points=0,
        ),
    ]
    state.sitting_out = []
    state.heat_timer_started_at = None
    state.cooldown_ends_at = None
    _save_heat_state(state)
    clear_votes()
    return _finish_write()


def set_max_cups(count: int) -> HeatInfo:
    """Update the per-team max cups (upper bound on a single match score)."""
    _set_state_fields(max_cups=count)
    return get_heat_info()


def set_frozen(frozen: bool) -> HeatInfo:
    """Freeze or unfreeze the tournament — admin-gated at the route level."""
    _set_state_fields(frozen=frozen)
    return get_heat_info()


def is_frozen() -> bool:
    """Return the current freeze state."""
    return _get_heat_state().frozen


def reset_tournament() -> HeatInfo:
    """Reset heat state to a fresh regular-phase tournament.

    Zeroes the heat counter, clears stored matchups and sitting-out,
    resets phase/knockout_seeds/frozen. The matches container is wiped
    separately at the route level so the drunk-replay path is a single
    admin action.
    """
    state = _get_heat_state()
    state.current_heat = 1
    state.stored_matchups = []
    state.sitting_out = []
    state.next_matchups = []
    state.next_sitting_out = []
    state.forecast_key = None
    state.heat_timer_started_at = None
    state.cooldown_ends_at = None
    state.cooldown_suppressed_heat = None
    state.phase = "regular"
    state.knockout_seeds = []
    state.knockout_seed_player_ids = []
    state.knockout_pending = []
    state.frozen = False
    _save_heat_state(state)
    clear_votes()
    return _finish_write(draw_lineup=True)


def set_heat(heat_number: int) -> HeatInfo:
    """Set the heat counter to an explicit value and return the new heat info.

    If the tournament is currently in a knockout phase (semifinals / finals /
    complete), rewinding the heat is treated as an admin rollback: the phase
    is reset to ``regular``, the bracket seeds are cleared, the freeze is
    released, and every persisted knockout match is deleted so the
    leaderboard + history match the restored regular-phase state. This holds
    for both modes (the Shuffled 1v1 bracket included).

    Written conditionally onto the latest state, so a concurrent timer start or
    setting change is not clobbered.
    """
    if _get_heat_state().phase != "regular":
        _purge_knockout_matches()
    matches = list_matches()
    players = list_players()

    def _rewind(latest: HeatState) -> HeatState:
        target = latest.model_copy(
            update={
                "current_heat": heat_number,
                "phase": "regular",
                "knockout_seeds": [],
                "knockout_seed_player_ids": [],
                "knockout_pending": [],
                "frozen": False if latest.phase != "regular" else latest.frozen,
            }
        )
        if target.mode == "shuffled":
            schedule = shuffle.generate_lineup(target, players, matches)
            matchups, sitting = schedule.matchups, schedule.sitting_out
        else:
            matchups, sitting = generate_matchups()
        rewound = target.model_copy(
            update={
                "stored_matchups": matchups,
                "sitting_out": sitting,
                "heat_timer_started_at": None,
                "cooldown_ends_at": None,
            }
        )
        # A heat chosen on purpose that is already fully scored stays put: no self-healed
        # cooldown. Any other heat clears the marker, so it cannot linger on a stale number.
        suppressed = heat_number if is_heat_finished(rewound, matches) else None
        return rewound.model_copy(update={"cooldown_suppressed_heat": suppressed})

    _update_state_if(lambda _latest: True, _rewind, raise_on_conflict=True)
    clear_votes()
    return _finish_write(draw_lineup=True)


def _purge_knockout_matches() -> None:
    """Delete every persisted match whose ``phase`` is not ``regular``.

    Used when an admin rewinds out of a bracket phase; leaves regular-phase
    scores untouched so the leaderboard remains correct.
    """
    from beerpong_api.dal.matches import delete_match, list_matches

    for m in list_matches():
        if m.phase != "regular":
            delete_match(m.id)


def start_heat_timer() -> HeatInfo:
    """Record a timer start 6 seconds in the future (for 5-count countdown) and return heat info.

    Writes only the timer field of the latest state, so it cannot clobber a concurrent
    auto-advance or vote.
    """
    started_at = timer_start_iso()
    _set_state_fields(heat_timer_started_at=started_at)
    return get_heat_info()


def set_timer_duration(seconds: int) -> HeatInfo:
    """Update the heat timer duration and return heat info."""
    _set_state_fields(timer_duration=seconds)
    return get_heat_info()


def set_tables(count: int) -> HeatInfo:
    """Update the tables count (number of physical tables) and return heat info."""
    _set_state_fields(tables=count)
    return _finish_write()


def set_appg_min_games(count: int) -> HeatInfo:
    """Update the minimum games a player needs before an APPG is shown."""
    _set_state_fields(appg_min_games=count)
    return get_heat_info()


def set_vote_threshold_pct(pct: int) -> HeatInfo:
    """Update the percentage of heat players that must vote to start the timer."""
    _set_state_fields(vote_threshold_pct=pct)
    return get_heat_info()


def _fresh_state_for_mode(mode: TournamentMode, template: HeatState) -> HeatState:
    """Build a pristine HeatState for ``mode`` with every setting at its default.

    Only the document identity (``id`` / ``tournament_id``) is carried over
    from ``template``; nothing else survives a mode switch.
    """
    return HeatState(
        id=template.id,
        tournamentId=template.tournament_id,
        mode=mode,
        tables=DEFAULT_TABLES_BY_MODE[mode],
        timer_duration=DEFAULT_TIMER_SECONDS,
        max_cups=DEFAULT_MAX_CUPS,
        appg_min_games=DEFAULT_APPG_MIN_GAMES,
        vote_threshold_pct=DEFAULT_VOTE_THRESHOLD_PCT,
    )


def switch_mode(mode: str) -> tuple[HeatInfo, int]:
    """Switch the tournament to ``mode`` and return ``(heat_info, matches_deleted)``.

    Wipes every match and all heat state, then resets ALL settings to the
    target mode's defaults (no per-mode memory). Players and fixed teams are
    untouched. Raises ``ValueError`` for an unknown mode, before anything is
    modified.
    """
    if mode not in TOURNAMENT_MODES:
        allowed = ", ".join(TOURNAMENT_MODES)
        raise ValueError(f"Unknown mode '{mode}'. Expected one of: {allowed}")
    target: TournamentMode = "fixed" if mode == "fixed" else "shuffled"

    deleted = reset_matches()
    _save_heat_state(_fresh_state_for_mode(target, _get_heat_state()))
    clear_votes()
    return _finish_write(draw_lineup=True), deleted
