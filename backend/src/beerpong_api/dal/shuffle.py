"""Shuffled-teams scheduling.

Every heat the active players are drawn into random 2v2 teams, one team pair
per table. The module is split in two layers:

* Pure scheduling (``select_players``, ``form_teams``, ``generate_schedule``):
  no I/O, takes an injectable ``random.Random`` so tests are deterministic.
* Thin state-aware helpers (``generate_lineup``, ``generate_forecast``,
  ``inputs_key``) that read players / matches and return new values. They never
  persist anything; ``dal/heat.py`` and ``dal/heat_schedule.py`` own the state.

Fairness rules, in priority order:

1. Fewest games first; ties go to whoever sat last heat, then a random draw.
2. A player who played the previous ``MAX_CONSECUTIVE_HEATS`` heats sits out
   while enough other active players wait to fill the tables.
3. Repeat partners are minimised (strong weight), then repeat opponents.
4. Leftover players sit out (never a 2v1); tables used = min(tables, active // 4).
"""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

from beerpong_api.dal._normalize import normalize_name
from beerpong_api.db.models import HeatMatchup, HeatState, MatchResult, Player

PLAYERS_PER_TABLE = 4
MAX_CONSECUTIVE_HEATS = 2
SHUFFLE_ATTEMPTS = 400
PARTNER_REPEAT_WEIGHT = 10
OPPONENT_REPEAT_WEIGHT = 1
# Tie-breaker only: a pair that partnered in the immediately preceding heat costs
# slightly more, so teams differ from the last game even when counts are equal.
RECENT_PARTNER_PENALTY = 5
TEAM_NAME_SEPARATOR = " & "

type Pair = frozenset[str]

_rng: random.Random = random.Random()


def get_rng() -> random.Random:
    """Return the RNG used for scheduling (seedable via :func:`set_rng`)."""
    return _rng


def set_rng(rng: random.Random) -> None:
    """Replace the scheduling RNG. Tests inject a seeded instance."""
    global _rng  # noqa: PLW0603 - mirrors the container setters in db/client.py
    _rng = rng


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlayedGame:
    """One played (or assumed-played) 2v2 game."""

    heat: int
    team1: tuple[str, ...]
    team2: tuple[str, ...]


@dataclass(frozen=True)
class History:
    """Per-player and per-pair counters derived from played games."""

    games: Mapping[str, int]
    partners: Mapping[Pair, int]
    opponents: Mapping[Pair, int]
    heats_played: Mapping[int, frozenset[str]]
    last_heat_partners: frozenset[Pair]


def games_from_matches(matches: Iterable[MatchResult]) -> list[PlayedGame]:
    """Regular-phase matches that carry player ids (shuffled mode)."""
    return [
        PlayedGame(m.heat, tuple(m.team1_player_ids), tuple(m.team2_player_ids))
        for m in matches
        if m.phase == "regular" and m.team1_player_ids and m.team2_player_ids
    ]


def games_from_matchups(heat: int, matchups: Iterable[HeatMatchup]) -> list[PlayedGame]:
    """Treat a heat's scheduled matchups as played (used by the forecast)."""
    return [
        PlayedGame(heat, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids))
        for mu in matchups
        if mu.team1_player_ids and mu.team2_player_ids
    ]


def build_history(
    games: Sequence[PlayedGame],
    *,
    pairings_only: Sequence[PlayedGame] = (),
    next_heat: int,
) -> History:
    """Count games, partners and opponents.

    ``pairings_only`` games contribute to partner / opponent counts but not to
    games played or streaks (used to steer a reshuffle away from the lineup it
    replaces without pretending that lineup was played).
    """
    played: dict[str, int] = defaultdict(int)
    partners: dict[Pair, int] = defaultdict(int)
    opponents: dict[Pair, int] = defaultdict(int)
    heats: dict[int, set[str]] = defaultdict(set)
    last_partners: set[Pair] = set()

    def _count_pairs(game: PlayedGame) -> None:
        for team in (game.team1, game.team2):
            for pair in combinations(team, 2):
                partners[frozenset(pair)] += 1
        for a in game.team1:
            for b in game.team2:
                opponents[frozenset((a, b))] += 1

    for game in games:
        _count_pairs(game)
        for player in (*game.team1, *game.team2):
            played[player] += 1
            heats[game.heat].add(player)
        if game.heat == next_heat - 1:
            for team in (game.team1, game.team2):
                last_partners.update(frozenset(pair) for pair in combinations(team, 2))

    for game in pairings_only:
        _count_pairs(game)

    return History(
        games=dict(played),
        partners=dict(partners),
        opponents=dict(opponents),
        heats_played={heat: frozenset(ids) for heat, ids in heats.items()},
        last_heat_partners=frozenset(last_partners),
    )


def consecutive_heats(history: History, player_id: str, next_heat: int) -> int:
    """How many heats immediately before ``next_heat`` the player was in."""
    streak = 0
    heat = next_heat - 1
    while player_id in history.heats_played.get(heat, frozenset()):
        streak += 1
        heat -= 1
    return streak


# ---------------------------------------------------------------------------
# Selection and team formation (pure)
# ---------------------------------------------------------------------------


def table_count(active_players: int, tables: int) -> int:
    """Tables actually used: never more than the room has, never a partial table."""
    return max(0, min(tables, active_players // PLAYERS_PER_TABLE))


def select_players(
    active_ids: Sequence[str],
    tables: int,
    history: History,
    next_heat: int,
    rng: random.Random,
) -> tuple[list[str], list[str]]:
    """Choose who plays. Returns ``(playing, sitting_out)``.

    Fewest games first with a random tiebreak. Players at the consecutive-heat
    cap are only used when the rested players cannot fill the seats.
    """
    ordered = sorted(active_ids)
    seats = table_count(len(ordered), tables) * PLAYERS_PER_TABLE
    if seats == 0:
        return [], ordered

    tiebreak = {player: rng.random() for player in ordered}
    streaks = {player: consecutive_heats(history, player, next_heat) for player in ordered}

    def _priority(player: str) -> tuple[int, int, float]:
        # Fewest games first. Among equals, prefer whoever sat last heat (shorter
        # streak), then a random draw.
        return (history.games.get(player, 0), streaks[player], tiebreak[player])

    rested = [p for p in ordered if streaks[p] < MAX_CONSECUTIVE_HEATS]
    capped = [p for p in ordered if streaks[p] >= MAX_CONSECUTIVE_HEATS]

    if len(rested) >= seats:
        playing = sorted(rested, key=_priority)[:seats]
    else:
        fill = sorted(capped, key=_priority)[: seats - len(rested)]
        playing = [*rested, *fill]

    chosen = set(playing)
    return playing, [p for p in ordered if p not in chosen]


type Team = tuple[str, str]
type TableLineup = tuple[Team, Team]


def _partner_cost(pair: Pair, history: History) -> int:
    repeats = history.partners.get(pair, 0)
    recent = RECENT_PARTNER_PENALTY if pair in history.last_heat_partners else 0
    return PARTNER_REPEAT_WEIGHT * repeats * repeats + recent


def _table_cost(table: TableLineup, history: History) -> int:
    team1, team2 = table
    cost = _partner_cost(frozenset(team1), history) + _partner_cost(frozenset(team2), history)
    for a in team1:
        for b in team2:
            repeats = history.opponents.get(frozenset((a, b)), 0)
            cost += OPPONENT_REPEAT_WEIGHT * repeats * repeats
    return cost


def form_teams(
    playing: Sequence[str],
    history: History,
    rng: random.Random,
    attempts: int = SHUFFLE_ATTEMPTS,
) -> list[TableLineup]:
    """Split the players into 2v2 tables: best of ``attempts`` random shuffles.

    Each shuffle is scored by repeat partners (strong weight) and repeat
    opponents (weaker); a shuffle with zero repeats ends the search early.
    """
    if len(playing) % PLAYERS_PER_TABLE != 0:
        raise ValueError("form_teams needs a multiple of four players")
    if not playing:
        return []

    base = sorted(playing)
    best: list[TableLineup] = []
    best_cost: int | None = None
    for _ in range(max(1, attempts)):
        order = list(base)
        rng.shuffle(order)
        lineup: list[TableLineup] = [
            ((order[i], order[i + 1]), (order[i + 2], order[i + 3]))
            for i in range(0, len(order), PLAYERS_PER_TABLE)
        ]
        cost = sum(_table_cost(table, history) for table in lineup)
        if best_cost is None or cost < best_cost:
            best, best_cost = lineup, cost
            if cost == 0:
                break
    return best


@dataclass(frozen=True)
class Schedule:
    """Result of one scheduling run: table lineup plus the players left out."""

    matchups: list[HeatMatchup]
    sitting_out: list[str]


def _team_label(team: Team, names: Mapping[str, str]) -> tuple[Team, str]:
    """Order a team alphabetically by display name and build its "A & B" label."""
    first, second = sorted(team, key=lambda p: (names.get(p, p), p))
    ordered: Team = (first, second)
    return ordered, TEAM_NAME_SEPARATOR.join(names.get(p, p) for p in ordered)


def generate_schedule(
    active: Sequence[Player],
    tables: int,
    history: History,
    next_heat: int,
    rng: random.Random,
) -> Schedule:
    """Pick who plays and draw the teams for one heat."""
    names = {p.id: normalize_name(p.name) for p in active}
    playing, sitting = select_players(list(names), tables, history, next_heat, rng)
    lineup = form_teams(playing, history, rng)

    matchups: list[HeatMatchup] = []
    for table_number, (team1, team2) in enumerate(lineup, start=1):
        ids1, name1 = _team_label(team1, names)
        ids2, name2 = _team_label(team2, names)
        if (name1, ids1) > (name2, ids2):
            (ids1, name1), (ids2, name2) = (ids2, name2), (ids1, name1)
        matchups.append(
            HeatMatchup(
                team1_name=name1,
                team2_name=name2,
                table=table_number,
                team1_player_ids=list(ids1),
                team2_player_ids=list(ids2),
            )
        )
    return Schedule(matchups=matchups, sitting_out=sitting)


# ---------------------------------------------------------------------------
# State-aware helpers (no persistence)
# ---------------------------------------------------------------------------


def active_players(players: Iterable[Player]) -> list[Player]:
    """Players eligible for scheduling."""
    return [p for p in players if p.active]


def recorded_lineup(heat: int, matches: Iterable[MatchResult]) -> list[HeatMatchup]:
    """Matchups rebuilt from the shuffled matches already recorded for ``heat``.

    The match documents carry the table, names and player ids, so a heat that
    is revisited (``set_heat``) or reached with results already present keeps
    exactly the games that were played.
    """
    by_table: dict[int, HeatMatchup] = {}
    for match in matches:
        if (
            match.heat == heat
            and match.phase == "regular"
            and match.table is not None
            and match.team1_player_ids
            and match.team2_player_ids
            and match.table not in by_table
        ):
            by_table[match.table] = HeatMatchup(
                team1_name=match.team1_name,
                team2_name=match.team2_name,
                table=match.table,
                team1_player_ids=list(match.team1_player_ids),
                team2_player_ids=list(match.team2_player_ids),
            )
    return [by_table[table] for table in sorted(by_table)]


def generate_lineup(
    state: HeatState,
    players: Iterable[Player],
    matches: Sequence[MatchResult],
    *,
    avoid: Sequence[HeatMatchup] = (),
) -> Schedule:
    """Draw the lineup for ``state.current_heat`` from the recorded history.

    Tables that already have a recorded result for this heat keep their played
    lineup; only the free tables are drawn, from the players not already seated.
    The heat's own recorded games are not part of the history for that draw.

    ``avoid`` is the lineup being replaced (reshuffle): its pairings count as
    already used, for this draw only, so the new draw differs where possible.
    """
    heat = state.current_heat
    fixed = recorded_lineup(heat, matches)
    history = build_history(
        games_from_matches(m for m in matches if m.heat != heat),
        pairings_only=games_from_matchups(heat, avoid),
        next_heat=heat,
    )
    seated = {pid for mu in fixed for pid in (*mu.team1_player_ids, *mu.team2_player_ids)}
    pool = [p for p in active_players(players) if p.id not in seated]
    taken = {mu.table for mu in fixed}
    free_tables = [t for t in range(1, state.tables + 1) if t not in taken]

    drawn = generate_schedule(pool, len(free_tables), history, heat, get_rng())
    numbered = [
        mu.model_copy(update={"table": table})
        for mu, table in zip(drawn.matchups, free_tables, strict=False)
    ]
    matchups = sorted([*fixed, *numbered], key=lambda mu: mu.table or 0)
    return Schedule(matchups=matchups, sitting_out=drawn.sitting_out)


def generate_forecast(
    state: HeatState,
    players: Iterable[Player],
    matches: Sequence[MatchResult],
) -> Schedule:
    """Forecast ``state.current_heat + 1`` assuming the current lineup is played."""
    heat = state.current_heat
    earlier = [m for m in matches if m.heat != heat]
    games = [*games_from_matches(earlier), *games_from_matchups(heat, state.stored_matchups)]
    history = build_history(games, next_heat=heat + 1)
    return generate_schedule(active_players(players), state.tables, history, heat + 1, get_rng())


def inputs_key(
    state: HeatState,
    players: Iterable[Player],
    matches: Sequence[MatchResult],
) -> str:
    """Fingerprint of everything the shuffled forecast depends on.

    The current heat's recorded scores are deliberately excluded: the forecast
    assumes the scheduled lineup is played, so recording it changes nothing.
    """
    lineup = [
        (mu.table, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids))
        for mu in state.stored_matchups
    ]
    history_ids = sorted(m.id for m in matches if m.heat != state.current_heat)
    payload = repr(
        (
            "shuffled",
            state.tables,
            state.current_heat,
            state.phase,
            sorted(p.id for p in active_players(players)),
            lineup,
            history_ids,
        )
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def display_names(player_ids: Iterable[str], players: Iterable[Player]) -> list[str]:
    """Sorted display names for ``player_ids`` (unknown / deleted ids are skipped)."""
    by_id = {p.id: normalize_name(p.name) for p in players}
    return sorted(by_id[pid] for pid in player_ids if pid in by_id)


def oldest_match(candidates: Iterable[MatchResult]) -> MatchResult | None:
    """The first-submitted match among ``candidates`` (None when empty).

    Duplicate documents for one slot are possible through the documented check-then-insert
    race; every lookup of "the match of a slot" uses this one rule so the heat view, the
    bracket advance and the champion cannot disagree about which score stands.
    """
    return min(candidates, key=lambda m: (m.created_at, m.id), default=None)


def recorded_tables(matches: Iterable[MatchResult], heat: int) -> set[int]:
    """Table numbers that already have a score recorded for ``heat``."""
    return {m.table for m in matches if m.heat == heat and m.table is not None}


def validate_lineup(
    state: HeatState,
    table: int | None,
    team1_ids: Sequence[str],
    team2_ids: Sequence[str],
) -> HeatMatchup:
    """Return the scheduled matchup for ``table`` or raise ``ValueError``.

    The submitted player ids must equal the stored lineup for that table
    (order within a team is irrelevant, sides are not).
    """
    if table is None:
        raise ValueError("Shuffled mode needs the table number of the match")
    scheduled = next((mu for mu in state.stored_matchups if mu.table == table), None)
    if scheduled is None:
        raise ValueError(
            f"Table {table} has no scheduled match in heat {state.current_heat}. "
            "Reload the page and pick a table from the current heat."
        )
    if set(team1_ids) != set(scheduled.team1_player_ids) or set(team2_ids) != set(
        scheduled.team2_player_ids
    ):
        raise ValueError(
            f"The players submitted for table {table} do not match the scheduled lineup "
            f"({scheduled.team1_name} vs {scheduled.team2_name}). Reload the page."
        )
    if len(team1_ids) != len(set(team1_ids)) or len(team2_ids) != len(set(team2_ids)):
        raise ValueError("A player cannot be listed twice on the same team")
    return scheduled
