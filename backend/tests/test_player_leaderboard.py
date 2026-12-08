"""Tests for GET /leaderboard/players (per-player points, APPG and ranking)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal.heat import set_appg_min_games
from beerpong_api.dal.players import create_player, set_player_active
from beerpong_api.db.client import get_container, get_players_container
from beerpong_api.db.models import MatchResult, Player, PlayerCreate
from beerpong_api.main import app

client = TestClient(app)

_NAMES = ("Alice", "Bob", "Cara", "Dan", "Eve", "Finn")


def _make_players(*names: str) -> dict[str, str]:
    """Create players and return ``{name: id}`` (names are title-cased on persist)."""
    return {name: create_player(PlayerCreate(name=name)).id for name in names}


def _insert_raw_player(player_id: str, name: str) -> None:
    """Persist a player verbatim, bypassing the DAL's name normalisation and uuid ids."""
    doc = Player(id=player_id, name=name).model_dump(by_alias=True)
    get_players_container().upsert_item(doc)  # pyright: ignore[reportUnknownMemberType]


def _insert_match(
    team1_ids: list[str],
    team2_ids: list[str],
    score1: int,
    score2: int,
    *,
    phase: str = "regular",
    team1_name: str = "Team A",
    team2_name: str = "Team B",
) -> None:
    match = MatchResult(
        team1_name=team1_name,
        team2_name=team2_name,
        team1_score=score1,
        team2_score=score2,
        phase=phase,
        team1_player_ids=team1_ids,
        team2_player_ids=team2_ids,
    )
    get_container().upsert_item(match.model_dump(by_alias=True))  # pyright: ignore[reportUnknownMemberType]


def _board() -> list[dict[str, Any]]:
    resp = client.get("/leaderboard/players")
    assert resp.status_code == 200
    return resp.json()


def _by_name(board: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(e for e in board if e["name"] == name)


def test_player_leaderboard_empty_state_returns_empty_list() -> None:
    assert _board() == []


def test_player_leaderboard_win_credits_both_teammates_cups_and_bonus() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 5)

    board = _board()

    for winner in ("Alice", "Bob"):
        entry = _by_name(board, winner)
        assert (entry["games"], entry["wins"], entry["losses"]) == (1, 1, 0)
        assert entry["total_cups"] == 6
        assert entry["total_points"] == 7
        assert entry["wins_per_game"] == 1.0
    for loser in ("Cara", "Dan"):
        entry = _by_name(board, loser)
        assert (entry["games"], entry["wins"], entry["losses"]) == (1, 0, 1)
        assert entry["total_cups"] == 5
        assert entry["total_points"] == 4
        assert entry["wins_per_game"] == 0.0


def test_player_leaderboard_tie_gives_cups_without_bonus_or_penalty() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 4, 4)

    board = _board()

    assert len(board) == 4
    for entry in board:
        assert (entry["games"], entry["wins"], entry["losses"]) == (1, 0, 0)
        assert entry["total_cups"] == 4
        assert entry["total_points"] == 4


def test_player_leaderboard_cup_stats_and_distinct_partners() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan", "Eve", "Finn")
    a, b, c, d, e, f = (ids[n] for n in _NAMES)
    _insert_match([a, b], [c, d], 6, 2)  # Alice 6 cups, partner Bob
    _insert_match([a, c], [e, f], 3, 6)  # Alice 3 cups, partner Cara
    _insert_match([a, b], [d, e], 5, 0)  # Alice 5 cups, partner Bob again

    entry = _by_name(_board(), "Alice")

    assert entry["games"] == 3
    assert (entry["wins"], entry["losses"]) == (2, 1)
    assert entry["total_cups"] == 14
    assert entry["total_points"] == 14 + 1 - 1 + 1
    assert entry["avg_cups"] == pytest.approx(14 / 3)
    assert (entry["min_cups"], entry["max_cups"]) == (3, 6)
    assert entry["distinct_partners"] == 2
    assert entry["wins_per_game"] == pytest.approx(2 / 3)


@pytest.mark.parametrize(("min_games", "expects_appg"), [(1, True), (2, True), (3, False)])
def test_player_leaderboard_appg_respects_min_games_threshold(
    min_games: int, expects_appg: bool
) -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    set_appg_min_games(min_games)
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2)
    _insert_match([ids["Alice"], ids["Cara"]], [ids["Bob"], ids["Dan"]], 6, 4)

    alice = _by_name(_board(), "Alice")

    assert alice["games"] == 2
    if expects_appg:
        assert alice["appg"] == pytest.approx((7 + 7) / 2)
    else:
        assert alice["appg"] is None


def test_player_leaderboard_appg_is_total_points_over_games() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    set_appg_min_games(3)
    for _ in range(3):
        _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2)

    board = _board()

    assert _by_name(board, "Alice")["appg"] == pytest.approx(7.0)
    assert _by_name(board, "Cara")["appg"] == pytest.approx(1.0)  # 2 cups - 1 per game


def test_player_leaderboard_ranks_every_appg_player_above_players_without() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan", "Eve")
    a, b, c, d, e = (ids[n] for n in ("Alice", "Bob", "Cara", "Dan", "Eve"))
    set_appg_min_games(2)
    _insert_match([a, b], [c, d], 1, 6)  # Alice/Bob lose: 0 points
    _insert_match([a, b], [c, e], 1, 6)  # Cara has 2 games (APPG 7); Dan, Eve 1 game (no APPG)

    board = _board()

    assert [e["name"] for e in board] == ["Cara", "Alice", "Bob", "Dan", "Eve"]
    assert [e["appg"] is None for e in board] == [False, False, False, True, True]
    # Dan and Eve hold more total points (7) than Alice/Bob (0) yet still rank below them.
    assert _by_name(board, "Dan")["total_points"] > _by_name(board, "Alice")["total_points"]


def test_player_leaderboard_total_points_breaks_appg_tie() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan", "Eve", "Finn")
    a, b, c, d, e, f = (ids[n] for n in _NAMES)
    set_appg_min_games(1)
    _insert_match([a, b], [c, d], 6, 0)  # Alice, Bob: 7 points
    _insert_match([a, e], [c, f], 6, 1)  # Alice, Eve: 7 points -> Alice 14 total over 2 games

    board = _board()

    tied = [x["name"] for x in board if x["appg"] == pytest.approx(7.0)]
    assert tied == ["Alice", "Bob", "Eve"]


def test_player_leaderboard_wins_per_game_breaks_total_points_tie() -> None:
    ids = _make_players("Xia", "Abe", "P1", "Q1", "P2", "Q2")
    xia, abe, p1, q1, p2, q2 = (ids[n] for n in ("Xia", "Abe", "P1", "Q1", "P2", "Q2"))
    set_appg_min_games(2)
    _insert_match([xia], [p1], 3, 2)  # Xia win, 3 cups -> 4 points
    _insert_match([xia], [q1], 4, 5)  # Xia loss, 4 cups -> 3 points
    _insert_match([abe], [p2], 3, 3)  # Abe tie, 3 cups -> 3 points
    _insert_match([abe], [q2], 4, 4)  # Abe tie, 4 cups -> 4 points

    board = _board()

    tied = [x for x in board if x["appg"] == pytest.approx(3.5)]
    assert [x["name"] for x in tied] == ["Xia", "Abe"]  # same APPG/points/cups; wpg 0.5 vs 0.0
    assert tied[0]["total_cups"] == tied[1]["total_cups"] == 7
    assert tied[0]["total_points"] == tied[1]["total_points"] == 7


def test_player_leaderboard_total_cups_breaks_wins_per_game_tie() -> None:
    ids = _make_players("Abe", "Zoe", "P1", "P2")
    abe, zoe, p1, p2 = (ids[n] for n in ("Abe", "Zoe", "P1", "P2"))
    set_appg_min_games(1)
    _insert_match([abe], [p1], 4, 4)  # Abe tie, 4 cups -> 4 points, wpg 0
    _insert_match([zoe], [p2], 5, 6)  # Zoe loss, 5 cups -> 4 points, wpg 0

    board = _board()

    tied = [x["name"] for x in board if x["name"] in {"Abe", "Zoe"}]
    assert tied == ["Zoe", "Abe"]  # Zoe has more cups despite sorting later by name


def test_player_leaderboard_name_breaks_full_tie_ascending() -> None:
    ids = _make_players("Zed", "Amy", "Bea", "Cal", "Dot", "Eli", "Fay", "Gus")
    set_appg_min_games(1)
    _insert_match([ids["Zed"], ids["Amy"]], [ids["Bea"], ids["Cal"]], 6, 2)
    _insert_match([ids["Dot"], ids["Eli"]], [ids["Fay"], ids["Gus"]], 6, 3)

    board = _board()

    top = [x["name"] for x in board if x["appg"] == pytest.approx(7.0)]
    assert top == ["Amy", "Dot", "Eli", "Zed"]


def test_player_leaderboard_without_appg_sorts_by_total_points_then_name() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    set_appg_min_games(5)
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2)

    board = _board()

    assert all(x["appg"] is None for x in board)
    assert [(x["name"], x["total_points"]) for x in board] == [
        ("Alice", 7),
        ("Bob", 7),
        ("Cara", 1),
        ("Dan", 1),
    ]


def test_player_leaderboard_without_appg_wins_per_game_breaks_total_points_tie() -> None:
    ids = _make_players("Xia", "Abe", "P1", "Q1", "P2", "Q2")
    xia, abe, p1, q1, p2, q2 = (ids[n] for n in ("Xia", "Abe", "P1", "Q1", "P2", "Q2"))
    set_appg_min_games(5)
    _insert_match([xia], [p1], 3, 2)  # Xia win, 3 cups -> 4 points
    _insert_match([xia], [q1], 4, 5)  # Xia loss, 4 cups -> 3 points
    _insert_match([abe], [p2], 3, 3)  # Abe tie, 3 cups -> 3 points
    _insert_match([abe], [q2], 4, 4)  # Abe tie, 4 cups -> 4 points

    board = _board()

    assert all(x["appg"] is None for x in board)
    tied = [x for x in board if x["name"] in {"Xia", "Abe"}]
    assert [x["name"] for x in tied] == ["Xia", "Abe"]  # wpg 0.5 beats 0.0 despite name order
    assert tied[0]["total_points"] == tied[1]["total_points"] == 7
    assert tied[0]["total_cups"] == tied[1]["total_cups"] == 7


def test_player_leaderboard_without_appg_total_cups_breaks_wins_per_game_tie() -> None:
    ids = _make_players("Abe", "Zoe", "P1", "P2")
    abe, zoe, p1, p2 = (ids[n] for n in ("Abe", "Zoe", "P1", "P2"))
    set_appg_min_games(5)
    _insert_match([abe], [p1], 4, 4)  # Abe tie, 4 cups -> 4 points, wpg 0
    _insert_match([zoe], [p2], 5, 6)  # Zoe loss, 5 cups -> 4 points, wpg 0

    board = _board()

    assert all(x["appg"] is None for x in board)
    tied = [x["name"] for x in board if x["name"] in {"Abe", "Zoe"}]
    assert tied == ["Zoe", "Abe"]  # Zoe has more cups despite sorting later by name


def test_player_leaderboard_name_tiebreak_ignores_case() -> None:
    # Raw insert: the DAL title-cases names on create, so mixed case needs a direct write.
    _insert_raw_player("id-1", "Bob")
    _insert_raw_player("id-2", "alice")

    board = _board()

    # Plain string order would put "Bob" before "alice"; casefold order is alice, Bob.
    assert [x["name"] for x in board] == ["alice", "Bob"]


def test_player_leaderboard_player_id_is_final_tiebreak_for_identical_names() -> None:
    _insert_raw_player("id-2", "Sam")
    _insert_raw_player("id-3", "Sam")
    _insert_raw_player("id-1", "Sam")

    board = _board()

    assert [x["player_id"] for x in board] == ["id-1", "id-2", "id-3"]


def test_player_leaderboard_inactive_players_are_included_flagged() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2)
    set_player_active(ids["Bob"], False)

    board = _board()

    assert len(board) == 4
    assert _by_name(board, "Bob")["active"] is False
    assert _by_name(board, "Bob")["games"] == 1
    assert _by_name(board, "Alice")["active"] is True


def test_player_leaderboard_player_without_games_listed_with_empty_stats() -> None:
    _make_players("Alice")

    entry = _by_name(_board(), "Alice")

    assert entry["games"] == 0
    assert entry["appg"] is None
    assert entry["total_points"] == 0
    assert entry["min_cups"] is None
    assert entry["max_cups"] is None
    assert entry["avg_cups"] == 0.0
    assert entry["wins_per_game"] == 0.0
    assert entry["distinct_partners"] == 0


@pytest.mark.parametrize("phase", ["semifinals", "finals"])
def test_player_leaderboard_knockout_matches_are_excluded(phase: str) -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2, phase=phase)

    board = _board()

    assert all(e["games"] == 0 for e in board)
    assert all(e["total_points"] == 0 for e in board)


def test_player_leaderboard_fixed_mode_matches_without_player_ids_are_ignored() -> None:
    _make_players("Alice", "Bob")
    _insert_match([], [], 6, 2, team1_name="Alpha", team2_name="Beta")

    board = _board()

    assert {e["name"] for e in board} == {"Alice", "Bob"}
    assert all(e["games"] == 0 for e in board)


def test_player_leaderboard_orphaned_player_ids_are_skipped_without_crashing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = _make_players("Alice", "Bob", "Cara")
    ghost = "deleted-player-id"
    _insert_match([ids["Alice"], ghost], [ids["Bob"], ids["Cara"]], 6, 2)

    with caplog.at_level(logging.WARNING):
        board = _board()

    assert {e["name"] for e in board} == {"Alice", "Bob", "Cara"}
    alice = _by_name(board, "Alice")
    assert alice["games"] == 1
    assert alice["total_points"] == 7
    assert alice["distinct_partners"] == 0  # the only partner no longer exists
    assert _by_name(board, "Bob")["distinct_partners"] == 1
    assert ghost in caplog.text


def test_player_leaderboard_team_lists_with_duplicate_ids_count_once() -> None:
    ids = _make_players("Alice", "Bob", "Cara")
    _insert_match([ids["Alice"], ids["Alice"]], [ids["Bob"], ids["Cara"]], 6, 2)

    entry = _by_name(_board(), "Alice")

    assert entry["games"] == 1
    assert entry["total_points"] == 7
    assert entry["distinct_partners"] == 0


def test_team_leaderboard_unchanged_by_player_matches() -> None:
    ids = _make_players("Alice", "Bob", "Cara", "Dan")
    _insert_match([ids["Alice"], ids["Bob"]], [ids["Cara"], ids["Dan"]], 6, 2)

    resp = client.get("/leaderboard")

    assert resp.status_code == 200
    data = {e["team_name"]: e for e in resp.json()}
    assert data["Team A"]["total_score"] == 7
    assert data["Team B"]["total_score"] == 1
    assert set(data["Team A"]) == {
        "team_name",
        "total_score",
        "total_wins",
        "total_loss",
        "total_matches",
    }
