"""Tests for the pure shuffled-teams scheduling functions (seeded, deterministic)."""

from __future__ import annotations

import random

import pytest

from beerpong_api.dal import shuffle
from beerpong_api.dal.shuffle import PlayedGame
from beerpong_api.db.models import HeatMatchup, Player


def _players(count: int, *, inactive: frozenset[int] = frozenset()) -> list[Player]:
    return [
        Player(id=f"p{i:02d}", name=f"P{i:02d}", active=i not in inactive) for i in range(count)
    ]


def _game(heat: int, team1: tuple[str, ...], team2: tuple[str, ...]) -> PlayedGame:
    return PlayedGame(heat=heat, team1=team1, team2=team2)


def _history(games: list[PlayedGame], next_heat: int) -> shuffle.History:
    return shuffle.build_history(games, next_heat=next_heat)


def _ids(matchups: list[HeatMatchup]) -> set[str]:
    return {pid for mu in matchups for pid in (*mu.team1_player_ids, *mu.team2_player_ids)}


def _run_heats(
    players: list[Player], tables: int, heats: int, seed: int
) -> tuple[list[PlayedGame], list[list[str]]]:
    """Schedule ``heats`` consecutive heats, assuming every scheduled game is played."""
    rng = random.Random(seed)
    games: list[PlayedGame] = []
    sitting_per_heat: list[list[str]] = []
    for heat in range(1, heats + 1):
        schedule = shuffle.generate_schedule(
            shuffle.active_players(players), tables, _history(games, heat), heat, rng
        )
        games.extend(
            _game(heat, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids))
            for mu in schedule.matchups
        )
        sitting_per_heat.append(schedule.sitting_out)
    return games, sitting_per_heat


# ── Tables used / leftovers ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("active", "tables", "expected"),
    [(0, 3, 0), (3, 1, 0), (4, 1, 1), (7, 2, 1), (8, 2, 2), (8, 5, 2), (14, 3, 3), (14, 4, 3)],
)
def test_table_count_is_min_of_tables_and_full_tables(
    active: int, tables: int, expected: int
) -> None:
    assert shuffle.table_count(active, tables) == expected


@pytest.mark.parametrize(
    ("count", "tables", "playing", "sitting"),
    [(3, 1, 0, 3), (4, 1, 4, 0), (5, 1, 4, 1), (6, 2, 4, 2), (7, 2, 4, 3), (9, 2, 8, 1)],
)
def test_schedule_leftovers_sit_out_and_never_form_partial_tables(
    count: int, tables: int, playing: int, sitting: int
) -> None:
    schedule = shuffle.generate_schedule(
        _players(count), tables, _history([], 1), 1, random.Random(1)
    )

    assert len(_ids(schedule.matchups)) == playing
    assert len(schedule.sitting_out) == sitting
    assert all(
        len(mu.team1_player_ids) == 2 and len(mu.team2_player_ids) == 2 for mu in schedule.matchups
    )
    assert _ids(schedule.matchups).isdisjoint(schedule.sitting_out)


def test_schedule_numbers_tables_from_one_and_labels_teams() -> None:
    schedule = shuffle.generate_schedule(_players(8), 2, _history([], 1), 1, random.Random(3))

    assert [mu.table for mu in schedule.matchups] == [1, 2]
    for mu in schedule.matchups:
        assert " & " in mu.team1_name
        assert mu.team1_name == " & ".join(f"P{pid[1:]}" for pid in mu.team1_player_ids)


# ── Selection ────────────────────────────────────────────────────────


def test_select_players_prefers_fewest_games() -> None:
    ids = [p.id for p in _players(6)]
    games = [_game(1, ("p00", "p01"), ("p02", "p03"))]

    playing, sitting = shuffle.select_players(ids, 1, _history(games, 2), 2, random.Random(1))

    assert {"p04", "p05"} <= set(playing)
    assert len(sitting) == 2
    assert set(sitting) <= {"p00", "p01", "p02", "p03"}


def test_select_players_random_tiebreak_is_seeded() -> None:
    ids = [p.id for p in _players(9)]
    history = _history([], 1)

    first = shuffle.select_players(ids, 2, history, 1, random.Random(7))
    again = shuffle.select_players(ids, 2, history, 1, random.Random(7))
    seen = {
        frozenset(shuffle.select_players(ids, 2, history, 1, random.Random(seed))[1])
        for seed in range(30)
    }

    assert first == again
    assert len(seen) > 1  # the tiebreak really is random across seeds


def test_select_players_caps_consecutive_heats_when_others_can_fill_tables() -> None:
    ids = [p.id for p in _players(5)]
    # p00..p03 played heats 1 and 2 (streak 2); p04 sat both. Only p04 is rested.
    games = [
        _game(1, ("p00", "p01"), ("p02", "p03")),
        _game(2, ("p00", "p01"), ("p02", "p03")),
    ]

    playing, sitting = shuffle.select_players(ids, 1, _history(games, 3), 3, random.Random(1))

    # One rested player cannot fill 4 seats, so the cap yields; p04 must play.
    assert "p04" in playing
    assert len(playing) == 4
    assert len(sitting) == 1


def test_select_players_sits_capped_player_even_when_they_have_the_fewest_games() -> None:
    ids = [p.id for p in _players(8)]
    # p00 has the fewest games (2) but played heats 8 and 9; the rest have 3 older games.
    games = [
        _game(8, ("p00", "p09"), ("p10", "p11")),
        _game(9, ("p00", "p09"), ("p10", "p11")),
        *(_game(h, ("p01", "p02"), ("p03", "p04")) for h in (1, 2, 3)),
        *(_game(h, ("p05", "p06"), ("p07", "p12")) for h in (1, 2, 3)),
    ]

    for seed in range(20):
        playing, _ = shuffle.select_players(ids, 1, _history(games, 10), 10, random.Random(seed))
        assert "p00" not in playing


def test_consecutive_heats_counts_unbroken_run_before_next_heat() -> None:
    games = [
        _game(1, ("a", "b"), ("c", "d")),
        _game(2, ("a", "b"), ("c", "d")),
        _game(4, ("a", "e"), ("c", "d")),
    ]
    history = _history(games, 5)

    assert shuffle.consecutive_heats(history, "a", 5) == 1  # heat 4 only, heat 3 broke it
    assert shuffle.consecutive_heats(history, "b", 5) == 0
    assert shuffle.consecutive_heats(history, "a", 3) == 2


# ── Team formation ───────────────────────────────────────────────────


def test_form_teams_requires_full_tables() -> None:
    with pytest.raises(ValueError, match="multiple of four"):
        shuffle.form_teams(["a", "b", "c"], _history([], 1), random.Random(1))


def test_form_teams_avoids_repeat_partners() -> None:
    # a-b and c-d have partnered; the only repeat-free splits pair a/b with c/d.
    games = [_game(1, ("a", "b"), ("c", "d"))]

    for seed in range(15):
        ((team1, team2),) = shuffle.form_teams(
            ["a", "b", "c", "d"], _history(games, 2), random.Random(seed)
        )
        assert {frozenset(team1), frozenset(team2)}.isdisjoint(
            {frozenset(("a", "b")), frozenset(("c", "d"))}
        )


def test_form_teams_prefers_repeat_opponents_over_repeat_partners() -> None:
    # 8 players; (a,b) have partnered a lot. Splitting them is worth a repeat opponent.
    games = [_game(h, ("a", "b"), ("c", "d")) for h in range(1, 4)]
    players = ["a", "b", "c", "d", "e", "f", "g", "h"]

    for seed in range(10):
        lineup = shuffle.form_teams(players, _history(games, 4), random.Random(seed))
        teams = {frozenset(t) for table in lineup for t in table}
        assert frozenset(("a", "b")) not in teams
        assert frozenset(("c", "d")) not in teams


def test_form_teams_four_players_who_all_partnered_differ_from_last_game() -> None:
    # All three pairings used once; AD|BC was the most recent.
    games = [
        _game(1, ("a", "b"), ("c", "d")),
        _game(2, ("a", "c"), ("b", "d")),
        _game(3, ("a", "d"), ("b", "c")),
    ]

    for seed in range(15):
        ((team1, team2),) = shuffle.form_teams(
            ["a", "b", "c", "d"], _history(games, 4), random.Random(seed)
        )
        assert {frozenset(team1), frozenset(team2)} != {
            frozenset(("a", "d")),
            frozenset(("b", "c")),
        }


# ── Whole-tournament properties ──────────────────────────────────────


@pytest.mark.parametrize(
    ("count", "tables"), [(5, 1), (6, 1), (7, 2), (9, 2), (10, 2), (11, 3), (14, 3)]
)
def test_run_keeps_game_counts_within_one_and_respects_consecutive_cap(
    count: int, tables: int
) -> None:
    players = _players(count)
    seats = shuffle.table_count(count, tables) * 4
    rng = random.Random(11)
    games: list[PlayedGame] = []

    for heat in range(1, 13):
        history = _history(games, heat)
        schedule = shuffle.generate_schedule(players, tables, history, heat, rng)
        rested = [p.id for p in players if shuffle.consecutive_heats(history, p.id, heat) < 2]
        playing = _ids(schedule.matchups)
        if len(rested) >= seats:
            assert all(pid in rested for pid in playing), f"heat {heat}: capped player scheduled"
        games.extend(
            _game(heat, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids))
            for mu in schedule.matchups
        )
        counts = _history(games, heat + 1).games
        totals = [counts.get(p.id, 0) for p in players]
        assert max(totals) - min(totals) <= 1, f"heat {heat}: spread {totals}"


def test_run_with_eight_players_two_tables_minimises_repeat_partners() -> None:
    games, _ = _run_heats(_players(8), 2, 4, seed=5)

    history = _history(games, 5)

    # 4 heats x 4 teams = 16 partnerships out of 28 possible: all can be distinct.
    assert sum(count - 1 for count in history.partners.values() if count > 1) <= 1


def test_inactive_players_are_never_scheduled() -> None:
    players = _players(10, inactive=frozenset({0, 1}))
    games, sitting = _run_heats(players, 2, 6, seed=2)

    scheduled = {pid for game in games for pid in (*game.team1, *game.team2)}
    assert scheduled.isdisjoint({"p00", "p01"})
    assert all("p00" not in s and "p01" not in s for s in sitting)


def test_reactivated_player_catches_up_but_respects_the_cap() -> None:
    everyone = _players(9)
    veterans = [p for p in everyone if p.id != "p08"]
    games, _ = _run_heats(veterans, 2, 4, seed=4)
    rng = random.Random(9)

    streaks: list[int] = []
    for heat in range(5, 9):
        history = _history(games, heat)
        schedule = shuffle.generate_schedule(everyone, 2, history, heat, rng)
        if heat == 5:
            assert "p08" in _ids(schedule.matchups)  # zero games: first in line
        games.extend(
            _game(heat, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids))
            for mu in schedule.matchups
        )
        streaks.append(shuffle.consecutive_heats(_history(games, heat + 1), "p08", heat + 1))

    assert max(streaks) <= 4  # 9 players / 2 tables: one sitter, so the cap must yield


def test_reshuffle_avoid_steers_the_new_draw_away_from_the_old_lineup() -> None:
    players = _players(8)
    base = shuffle.generate_schedule(players, 2, _history([], 1), 1, random.Random(1))
    old_pairs = {
        frozenset(team)
        for mu in base.matchups
        for team in (mu.team1_player_ids, mu.team2_player_ids)
    }

    avoid = shuffle.games_from_matchups(1, base.matchups)
    history = shuffle.build_history([], pairings_only=avoid, next_heat=1)
    redraw = shuffle.generate_schedule(players, 2, history, 1, random.Random(1))
    new_pairs = {
        frozenset(team)
        for mu in redraw.matchups
        for team in (mu.team1_player_ids, mu.team2_player_ids)
    }

    assert old_pairs.isdisjoint(new_pairs)
