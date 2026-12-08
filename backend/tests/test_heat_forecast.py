"""Tests for the next-heat forecast (next_matchups / next_sitting_out), both modes."""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal import shuffle
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
    _save_heat_state,  # pyright: ignore[reportPrivateUsage]
    generate_matchups,
)
from beerpong_api.dal.matches import list_matches
from beerpong_api.dal.players import create_player, list_players
from beerpong_api.dal.teams import create_team
from beerpong_api.db.models import HeatState, PlayerCreate, TeamCreate
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}


@pytest.fixture(autouse=True)
def _seeded_rng() -> Iterator[None]:
    shuffle.set_rng(random.Random(7))
    yield
    shuffle.set_rng(random.Random())


def _heat() -> dict[str, Any]:
    resp = client.get("/heat")
    assert resp.status_code == 200
    return resp.json()


def _add_players(count: int, prefix: str = "P") -> list[str]:
    return [create_player(PlayerCreate(name=f"{prefix}{i:02d}")).id for i in range(count)]


def _playing_ids(matchups: list[dict[str, Any]]) -> set[str]:
    return {pid for mu in matchups for pid in (*mu["team1_player_ids"], *mu["team2_player_ids"])}


def _pairs(matchups: list[dict[str, Any]]) -> list[frozenset[str]]:
    return [frozenset((mu["team1_name"], mu["team2_name"])) for mu in matchups]


# ── Shuffled forecast ────────────────────────────────────────────────


def test_shuffled_forecast_assumes_the_current_lineup_is_played() -> None:
    _add_players(6)

    data = _heat()

    # Two players sit now (0 games); they lead the forecast ahead of anyone who plays now.
    assert set(data["sitting_out_player_ids"]) <= _playing_ids(data["next_matchups"])
    assert len(data["next_matchups"]) == 1
    assert len(data["next_sitting_out"]) == 2
    assert set(data["next_sitting_out_player_ids"]).isdisjoint(_playing_ids(data["next_matchups"]))


def test_shuffled_forecast_is_persisted_on_heat_state() -> None:
    _add_players(8)
    client.post("/heat/tables", json={"count": 2}, headers=ADMIN)

    data = _heat()

    state = _get_heat_state()
    assert [mu.model_dump() for mu in state.next_matchups] == data["next_matchups"]
    assert state.next_sitting_out == data["next_sitting_out_player_ids"]
    assert state.forecast_key


def test_shuffled_forecast_is_recomputed_when_a_player_is_toggled_inactive() -> None:
    _add_players(10)
    client.post("/heat/tables", json={"count": 2}, headers=ADMIN)
    before = _heat()
    victim = next(iter(_playing_ids(before["next_matchups"])))

    resp = client.post(f"/players/{victim}/active", json={"active": False}, headers=ADMIN)

    # Persisted by the toggle itself, before any further GET /heat.
    assert resp.status_code == 200
    persisted = _get_heat_state()
    assert victim not in {pid for mu in persisted.next_matchups for pid in mu.team1_player_ids}
    assert victim not in {pid for mu in persisted.next_matchups for pid in mu.team2_player_ids}
    assert victim not in persisted.next_sitting_out


def test_shuffled_forecast_includes_a_reactivated_player_again() -> None:
    ids = _add_players(9)
    client.post("/heat/tables", json={"count": 2}, headers=ADMIN)
    client.post(f"/players/{ids[0]}/active", json={"active": False}, headers=ADMIN)
    assert ids[0] not in _heat()["next_sitting_out_player_ids"]

    client.post(f"/players/{ids[0]}/active", json={"active": True}, headers=ADMIN)
    data = _heat()

    # 9 active, one table slot short of 10: the reactivated player is eligible (zero games).
    assert ids[0] in _playing_ids(data["next_matchups"]) | set(data["next_sitting_out_player_ids"])


def test_shuffled_forecast_is_recomputed_on_settings_change_but_current_lineup_is_kept() -> None:
    _add_players(12)
    before = _heat()  # default shuffled: one table
    assert len(before["matchups"]) == 1
    assert len(before["next_matchups"]) == 1

    resp = client.post("/heat/tables", json={"count": 2}, headers=ADMIN)

    data = resp.json()
    assert len(data["next_matchups"]) == 2
    assert data["matchups"] == before["matchups"]  # the stored lineup never re-rolls


def test_shuffled_forecast_is_stable_across_reads() -> None:
    _add_players(10)
    client.post("/heat/tables", json={"count": 2}, headers=ADMIN)

    first = _heat()
    shuffle.set_rng(random.Random(12345))
    second = _heat()

    assert first["next_matchups"] == second["next_matchups"]
    assert first["next_sitting_out"] == second["next_sitting_out"]


def test_shuffled_forecast_empty_without_enough_players() -> None:
    _add_players(3)

    data = _heat()

    assert data["next_matchups"] == []
    assert len(data["next_sitting_out"]) == 3


def test_mode_switch_clears_the_forecast() -> None:
    _add_players(8)
    assert _heat()["next_matchups"]

    resp = client.post("/admin/mode", json={"mode": "fixed"}, headers=ADMIN)

    data = resp.json()
    assert data["next_matchups"] == []
    assert data["next_sitting_out"] == []


def test_reset_tournament_redraws_the_lineup_and_forecast_from_scratch() -> None:
    _add_players(8)
    client.post("/heat/tables", json={"count": 2}, headers=ADMIN)
    first = _heat()
    for mu in first["matchups"]:
        client.post(
            "/matches",
            json={
                "team1_name": mu["team1_name"],
                "team2_name": mu["team2_name"],
                "team1_score": 6,
                "team2_score": 1,
                "table": mu["table"],
                "team1_player_ids": mu["team1_player_ids"],
                "team2_player_ids": mu["team2_player_ids"],
            },
        )
    client.post("/heat/start-next", headers=ADMIN)

    resp = client.post("/admin/reset-tournament", headers=ADMIN)

    assert resp.status_code == 200
    data = _heat()
    assert data["current_heat"] == 1
    assert all(not mu["recorded"] for mu in data["matchups"])
    assert data["next_matchups"]
    state = _get_heat_state()
    assert state.forecast_key == shuffle.inputs_key(state, list_players(), list_matches())


# ── Fixed-mode forecast (dry run of the existing scheduler) ──────────


def _fixed_state(tables: int) -> None:
    _save_heat_state(HeatState(mode="fixed", tables=tables))


def _register_team(name: str) -> None:
    ids = [create_player(PlayerCreate(name=f"{name}{i}")).id for i in (1, 2)]
    create_team(TeamCreate(name=name, member_ids=ids))


def _register_teams(count: int) -> list[str]:
    names = [f"Team{chr(ord('A') + i)}" for i in range(count)]
    for name in names:
        _register_team(name)
    return names


def _record_fixed(heat: dict[str, Any], round_number: int) -> None:
    for index, mu in enumerate(heat["matchups"]):
        s2 = (round_number + index) % 6
        resp = client.post(
            "/matches",
            json={
                "team1_name": mu["team1_name"],
                "team2_name": mu["team2_name"],
                "team1_score": 6,
                "team2_score": s2,
            },
        )
        assert resp.status_code == 201


def test_fixed_forecast_is_the_next_round_not_a_repeat_of_the_current_one() -> None:
    _fixed_state(8)
    _register_teams(4)

    data = _heat()

    assert len(data["matchups"]) == len(data["next_matchups"]) == 2
    assert set(_pairs(data["matchups"])).isdisjoint(_pairs(data["next_matchups"]))
    assert data["next_sitting_out"] == []


def test_fixed_forecast_with_odd_team_count_brings_the_sitter_back() -> None:
    _fixed_state(8)
    _register_teams(5)

    data = _heat()

    assert len(data["teams_sitting_out"]) == 1
    sitter = data["teams_sitting_out"][0]
    playing_next = {
        name for mu in data["next_matchups"] for name in (mu["team1_name"], mu["team2_name"])
    }
    assert sitter in playing_next  # fewest matches plays next
    assert len(data["next_sitting_out"]) == 1


def test_fixed_forecast_is_persisted_and_stable_across_reads() -> None:
    _fixed_state(8)
    _register_teams(6)

    first = _heat()
    second = _heat()

    assert first["next_matchups"] == second["next_matchups"]
    state = _get_heat_state()
    assert [mu.model_dump() for mu in state.next_matchups] == first["next_matchups"]
    assert state.forecast_key


def test_fixed_forecast_recomputes_when_the_tables_setting_changes() -> None:
    _fixed_state(8)
    _register_teams(6)
    before = _heat()
    assert len(before["next_matchups"]) == 3

    data = client.post("/heat/tables", json={"count": 2}, headers=ADMIN).json()

    assert len(data["next_matchups"]) == 2
    assert len(data["next_sitting_out"]) == 2


@pytest.mark.parametrize(
    ("teams", "tables"),
    [(4, 8), (5, 8), (6, 8), (7, 8), (6, 1), (6, 2), (7, 2), (8, 3)],
)
def test_fixed_forecast_matches_the_real_next_heat_across_full_cycles(
    teams: int, tables: int
) -> None:
    """Round-robin cycle 1 -> 2 (cycle detection), odd counts and constrained tables."""
    _fixed_state(tables)
    _register_teams(teams)

    heat = _heat()
    for round_number in range(2 * teams):
        _record_fixed(heat, round_number)
        forecast = _heat()  # standings now final for this heat -> forecast is exact
        advanced = client.post("/heat/start-next", headers=ADMIN).json()

        assert _pairs(advanced["matchups"]) == _pairs(forecast["next_matchups"])
        assert advanced["teams_sitting_out"] == forecast["next_sitting_out"]
        heat = advanced


def test_fixed_forecast_follows_a_team_added_mid_tournament() -> None:
    _fixed_state(8)
    _register_teams(4)
    heat = _heat()
    _record_fixed(heat, 0)
    client.post("/heat/start-next", headers=ADMIN)
    _register_team("Latecomer")

    data = _heat()

    assert (
        any("Latecomer" in (mu["team1_name"], mu["team2_name"]) for mu in data["next_matchups"])
        or "Latecomer" in data["next_sitting_out"]
    )
    _record_fixed(data, 1)
    forecast = _heat()
    advanced = client.post("/heat/start-next", headers=ADMIN).json()
    assert _pairs(advanced["matchups"]) == _pairs(forecast["next_matchups"])


def test_fixed_forecast_dry_run_leaves_stored_history_untouched() -> None:
    _fixed_state(8)
    _register_teams(4)
    _heat()

    assert client.get("/matches").json() == []
    assert client.get("/leaderboard").json() == []


def test_generate_matchups_with_explicit_matches_equals_the_default_for_stored_ones() -> None:
    _fixed_state(8)
    _register_teams(4)
    heat = _heat()
    _record_fixed(heat, 0)

    assert generate_matchups(matches=list_matches()) == generate_matchups()


def test_fixed_forecast_is_empty_in_knockout_phases() -> None:
    _fixed_state(8)
    _register_teams(4)
    heat = _heat()
    _record_fixed(heat, 0)
    client.post("/heat/start-next", headers=ADMIN)
    _record_fixed(_heat(), 1)
    client.post("/heat/start-next", headers=ADMIN)
    _record_fixed(_heat(), 2)

    resp = client.post("/admin/start-knockout", headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json()["next_matchups"] == []
    assert resp.json()["next_sitting_out"] == []
