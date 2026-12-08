"""API-level tests for the shuffled scheduler, per-table scoring and reshuffle."""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal import heat_schedule, shuffle
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
    _save_heat_state,  # pyright: ignore[reportPrivateUsage]
)
from beerpong_api.dal.matches import DuplicateMatchError, insert_match, list_matches
from beerpong_api.dal.players import create_player, list_players
from beerpong_api.dal.teams import create_team
from beerpong_api.db.client import get_state_container
from beerpong_api.db.models import (
    HeatMatchup,
    MatchCreate,
    MatchResult,
    Player,
    PlayerCreate,
    TeamCreate,
)
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}


@pytest.fixture(autouse=True)
def _seeded_rng() -> Iterator[None]:
    shuffle.set_rng(random.Random(2026))
    yield
    shuffle.set_rng(random.Random())


def _add_players(count: int, prefix: str = "P") -> list[str]:
    return [create_player(PlayerCreate(name=f"{prefix}{i:02d}")).id for i in range(count)]


def _heat() -> dict[str, Any]:
    resp = client.get("/heat")
    assert resp.status_code == 200
    return resp.json()


def _set_tables(count: int) -> None:
    assert client.post("/heat/tables", json={"count": count}, headers=ADMIN).status_code == 200


def _score(matchup: dict[str, Any], s1: int = 6, s2: int = 2, **overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "team1_name": matchup["team1_name"],
        "team2_name": matchup["team2_name"],
        "team1_score": s1,
        "team2_score": s2,
        "table": matchup["table"],
        "team1_player_ids": matchup["team1_player_ids"],
        "team2_player_ids": matchup["team2_player_ids"],
        **overrides,
    }
    return client.post("/matches", json=payload)


def _record_all(heat: dict[str, Any], s1: int = 6, s2: int = 2) -> None:
    for matchup in heat["matchups"]:
        if not matchup["recorded"]:
            assert _score(matchup, s1, s2).status_code == 201


def _next_heat() -> dict[str, Any]:
    resp = client.post("/heat/start-next", headers=ADMIN)
    assert resp.status_code == 200
    return resp.json()


def _playing_ids(matchups: list[dict[str, Any]]) -> set[str]:
    return {pid for mu in matchups for pid in (*mu["team1_player_ids"], *mu["team2_player_ids"])}


def _lineup_signature(matchups: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (mu["table"], tuple(mu["team1_player_ids"]), tuple(mu["team2_player_ids"]))
        for mu in matchups
    ]


def _model_signature(matchups: list[HeatMatchup]) -> list[tuple[Any, ...]]:
    return [(mu.table, tuple(mu.team1_player_ids), tuple(mu.team2_player_ids)) for mu in matchups]


# ── Lineup generation ────────────────────────────────────────────────


def test_get_heat_shuffled_fills_min_of_tables_and_full_tables() -> None:
    ids = _add_players(12)
    _set_tables(5)

    data = _heat()

    assert len(data["matchups"]) == 3
    assert [mu["table"] for mu in data["matchups"]] == [1, 2, 3]
    assert _playing_ids(data["matchups"]) <= set(ids)
    assert len(_playing_ids(data["matchups"])) == 12
    assert data["teams_sitting_out"] == []


def test_get_heat_shuffled_player_added_after_the_lineup_is_listed_as_sitting_out() -> None:
    first_ids = _add_players(5, prefix="A")
    assert len(_heat()["matchups"]) == 1  # the lineup is drawn and stored here
    late_ids = _add_players(3, prefix="L")

    data = _heat()

    assert set(data["sitting_out_player_ids"]) | _playing_ids(data["matchups"]) == (
        set(first_ids) | set(late_ids)
    )
    assert set(late_ids) <= set(data["sitting_out_player_ids"])
    assert len(data["teams_sitting_out"]) == 4


def test_get_heat_shuffled_inactive_late_player_is_not_listed_as_sitting_out() -> None:
    _add_players(5, prefix="A")
    assert len(_heat()["matchups"]) == 1
    late = _add_players(1, prefix="L")[0]
    client.post(f"/players/{late}/active", json={"active": False}, headers=ADMIN)

    data = _heat()

    assert late not in data["sitting_out_player_ids"]


def test_get_heat_shuffled_player_reenabled_after_the_draw_is_listed_as_sitting_out() -> None:
    _add_players(5, prefix="A")
    away = _add_players(1, prefix="L")[0]
    client.post(f"/players/{away}/active", json={"active": False}, headers=ADMIN)
    first = _heat()  # the lineup is drawn without the disabled player
    assert away not in first["sitting_out_player_ids"]
    client.post(f"/players/{away}/active", json={"active": True}, headers=ADMIN)

    data = _heat()

    assert away not in _playing_ids(data["matchups"])
    assert away in data["sitting_out_player_ids"]
    assert _lineup_signature(data["matchups"]) == _lineup_signature(first["matchups"])


def test_get_heat_shuffled_leftover_players_sit_out_with_names_and_ids() -> None:
    ids = _add_players(6)
    _set_tables(2)

    data = _heat()

    assert len(data["matchups"]) == 1
    assert len(data["teams_sitting_out"]) == 2
    assert data["teams_sitting_out"] == sorted(data["teams_sitting_out"])
    assert set(data["sitting_out_player_ids"]) | _playing_ids(data["matchups"]) == set(ids)
    for mu in data["matchups"]:
        assert mu["team1_name"] == " & ".join(sorted(n for n in mu["team1_name"].split(" & ")))
        assert len(mu["team1_player_ids"]) == len(mu["team2_player_ids"]) == 2


def test_get_heat_shuffled_stored_lineup_is_not_rerolled_on_refresh() -> None:
    _add_players(10)
    _set_tables(2)

    first = _heat()
    shuffle.set_rng(random.Random(999))  # a re-roll would now come out differently
    second = _heat()
    third = _heat()

    assert _lineup_signature(first["matchups"]) == _lineup_signature(second["matchups"])
    assert _lineup_signature(first["matchups"]) == _lineup_signature(third["matchups"])
    assert first["next_matchups"] == second["next_matchups"] == third["next_matchups"]


def test_get_heat_shuffled_with_fewer_than_four_players_is_empty_then_fills_up() -> None:
    _add_players(3)

    empty = _heat()
    _add_players(2, prefix="Q")
    filled = _heat()

    assert empty["matchups"] == []
    assert len(empty["teams_sitting_out"]) == 3
    assert len(filled["matchups"]) == 1


def test_get_heat_shuffled_never_schedules_inactive_players() -> None:
    ids = _add_players(8)
    _set_tables(2)
    assert (
        client.post(f"/players/{ids[0]}/active", json={"active": False}, headers=ADMIN).status_code
        == 200
    )
    # The stored lineup predates the toggle: reshuffle redraws with current flags.
    data = client.post("/heat/reshuffle", headers=ADMIN).json()

    assert ids[0] not in _playing_ids(data["matchups"])
    assert ids[0] not in data["sitting_out_player_ids"]
    assert ids[0] not in _playing_ids(data["next_matchups"])
    assert len(data["matchups"]) == 1  # 7 active -> one table


def test_get_heat_shuffled_ignores_fixed_teams_after_mode_switch() -> None:
    # Arrange - fixed teams exist, then the admin flips to shuffled
    for name, members in (("Alpha", ("A1", "A2")), ("Beta", ("B1", "B2"))):
        ids = [create_player(PlayerCreate(name=m)).id for m in members]
        create_team(TeamCreate(name=name, member_ids=ids))
    assert client.post("/admin/mode", json={"mode": "shuffled"}, headers=ADMIN).status_code == 200

    # Act
    data = _heat()

    # Assert - the player scheduler ran, not the team one, and it was stored that way
    assert data["mode"] == "shuffled"
    assert {mu["team1_name"] for mu in data["matchups"]} != {"Alpha", "Beta"}
    assert all(mu["team1_player_ids"] for mu in data["matchups"])
    assert all(mu.team1_player_ids for mu in _get_heat_state().stored_matchups)


def test_set_heat_in_shuffled_mode_draws_a_stable_lineup_for_that_heat() -> None:
    _add_players(8)
    _set_tables(2)

    resp = client.post("/heat/set", json={"heat": 5}, headers=ADMIN)
    again = _heat()

    assert resp.status_code == 200
    assert resp.json()["current_heat"] == 5
    assert len(resp.json()["matchups"]) == 2
    assert _lineup_signature(resp.json()["matchups"]) == _lineup_signature(again["matchups"])


# ── Per-table scoring ────────────────────────────────────────────────


def test_post_match_shuffled_stores_table_ids_and_display_names() -> None:
    _add_players(8)
    _set_tables(2)
    matchup = _heat()["matchups"][1]

    resp = _score(matchup, 6, 3)

    assert resp.status_code == 201
    saved = resp.json()
    assert saved["table"] == 2
    assert saved["team1_player_ids"] == matchup["team1_player_ids"]
    assert saved["team2_player_ids"] == matchup["team2_player_ids"]
    assert saved["team1_name"] == matchup["team1_name"]
    assert " & " in saved["team1_name"]
    assert saved["heat"] == 1
    assert saved["phase"] == "regular"


def test_post_match_shuffled_names_come_from_the_lineup_not_the_client() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    resp = _score(matchup, team1_name="  mallory ", team2_name="eve")

    assert resp.status_code == 201
    assert resp.json()["team1_name"] == matchup["team1_name"]
    assert resp.json()["team2_name"] == matchup["team2_name"]


def test_post_match_shuffled_does_not_require_registered_team_names() -> None:
    for name, members in (("Alpha", ("A1", "A2")), ("Beta", ("B1", "B2"))):
        ids = [create_player(PlayerCreate(name=m)).id for m in members]
        create_team(TeamCreate(name=name, member_ids=ids))
    matchup = _heat()["matchups"][0]

    resp = _score(matchup)

    assert resp.status_code == 201


def test_post_match_shuffled_same_heat_and_table_twice_returns_duplicate_error() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]
    assert _score(matchup).status_code == 201

    resp = _score(matchup, 1, 6)

    assert resp.status_code == 400
    assert "already been submitted" in resp.json()["detail"]
    assert len(client.get("/matches").json()) == 1


def test_post_match_shuffled_heat_is_server_authoritative() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    resp = _score(matchup, heat=99)

    assert resp.status_code == 201
    assert resp.json()["heat"] == 1


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda mu: {"table": 7}, id="unscheduled-table"),
        pytest.param(lambda mu: {"table": None}, id="missing-table"),
        pytest.param(lambda mu: {"team1_player_ids": []}, id="missing-ids"),
        pytest.param(
            lambda mu: {
                "team1_player_ids": mu["team2_player_ids"],
                "team2_player_ids": mu["team1_player_ids"],
            },
            id="sides-swapped",
        ),
        pytest.param(
            lambda mu: {"team1_player_ids": [mu["team1_player_ids"][0], "ghost"]},
            id="unknown-player",
        ),
        pytest.param(
            lambda mu: {"team1_player_ids": [mu["team1_player_ids"][0]] * 2},
            id="duplicate-player",
        ),
        pytest.param(
            lambda mu: {"team1_player_ids": [mu["team1_player_ids"][0], mu["team2_player_ids"][0]]},
            id="team2-player-listed-on-team1",
        ),
        pytest.param(
            lambda mu: {
                "team1_player_ids": [*mu["team1_player_ids"], mu["team2_player_ids"][0]],
            },
            id="team2-player-added-to-team1",
        ),
    ],
)
def test_post_match_shuffled_rejects_lineup_that_is_not_scheduled(mutate: Any) -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    resp = _score(matchup, **mutate(matchup))

    assert resp.status_code == 400
    assert client.get("/matches").json() == []


def test_post_match_shuffled_rejects_a_player_listed_twice_on_one_team() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]
    first, second = matchup["team1_player_ids"]

    resp = _score(matchup, team1_player_ids=[first, second, second])

    assert resp.status_code == 400
    assert "listed twice" in resp.json()["detail"]
    assert client.get("/matches").json() == []


def test_post_match_shuffled_accepts_players_in_either_order_within_a_team() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    resp = _score(matchup, team1_player_ids=list(reversed(matchup["team1_player_ids"])))

    assert resp.status_code == 201


def test_post_match_shuffled_rejects_score_above_max_cups_and_frozen() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    too_high = _score(matchup, 7, 0)
    client.post("/heat/frozen", json={"frozen": True}, headers=ADMIN)
    frozen = _score(matchup)

    assert too_high.status_code == 400
    assert frozen.status_code == 400


def test_post_match_shuffled_rejects_player_deleted_after_scheduling() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]
    assert client.delete("/admin/players", headers=ADMIN).status_code == 200

    resp = _score(matchup)

    assert resp.status_code == 400
    assert "no longer exists" in resp.json()["detail"]


def test_post_match_with_no_stored_lineup_generates_one_and_validates_against_it() -> None:
    _add_players(4)
    shuffle.set_rng(random.Random(5))
    peek = _heat()["matchups"][0]
    state = _get_heat_state()
    _save_heat_state(state.model_copy(update={"stored_matchups": [], "sitting_out": []}))
    shuffle.set_rng(random.Random(5))  # same draw as the peek

    resp = _score(peek)

    assert resp.status_code == 201
    assert _get_heat_state().stored_matchups


def test_post_match_in_fixed_mode_ignores_client_supplied_player_ids(fixed_mode: None) -> None:
    for name, members in (("Alpha", ("A1", "A2")), ("Beta", ("B1", "B2"))):
        ids = [create_player(PlayerCreate(name=m)).id for m in members]
        create_team(TeamCreate(name=name, member_ids=ids))

    resp = client.post(
        "/matches",
        json={
            "team1_name": "Alpha",
            "team2_name": "Beta",
            "team1_score": 6,
            "team2_score": 1,
            "team1_player_ids": ["whoever"],
        },
    )

    assert resp.status_code == 201
    assert resp.json()["team1_player_ids"] == []


def test_get_heat_shuffled_overlays_recorded_scores_per_table() -> None:
    _add_players(8)
    _set_tables(2)
    heat = _heat()
    _score(heat["matchups"][1], 2, 6)

    data = _heat()

    first, second = data["matchups"]
    assert first["recorded"] is False and first["team1_score"] is None
    assert second["recorded"] is True
    assert (second["team1_score"], second["team2_score"]) == (2, 6)
    assert second["winner"] == second["team2_name"]
    assert set(data["teams_recorded"]) == {second["team1_name"], second["team2_name"]}
    assert set(data["teams_not_recorded"]) == {first["team1_name"], first["team2_name"]}


# ── Reshuffle ────────────────────────────────────────────────────────


def test_reshuffle_redraws_every_table_and_persists_the_result() -> None:
    _add_players(8)
    _set_tables(2)
    before = _heat()

    resp = client.post("/heat/reshuffle", headers=ADMIN)

    assert resp.status_code == 200
    after = resp.json()
    assert len(after["matchups"]) == 2
    assert _lineup_signature(after["matchups"]) != _lineup_signature(before["matchups"])
    assert _lineup_signature(_heat()["matchups"]) == _lineup_signature(after["matchups"])


def test_reshuffle_recomputes_the_forecast_for_the_new_lineup() -> None:
    _add_players(10)
    _set_tables(2)
    _heat()

    after = client.post("/heat/reshuffle", headers=ADMIN).json()

    # The forecast assumes the new lineup is played: its two sitters (0 games) come first.
    assert set(after["sitting_out_player_ids"]) <= _playing_ids(after["next_matchups"])
    state = _get_heat_state()
    assert state.forecast_key == shuffle.inputs_key(state, list_players(), list_matches())


def test_reshuffle_is_blocked_once_any_score_is_recorded() -> None:
    _add_players(8)
    _set_tables(2)
    heat = _heat()
    _score(heat["matchups"][0])

    resp = client.post("/heat/reshuffle", headers=ADMIN)

    assert resp.status_code == 409
    assert _lineup_signature(_heat()["matchups"]) == _lineup_signature(heat["matchups"])


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Token": "nope"}], ids=["missing", "wrong"])
def test_reshuffle_requires_admin_token(headers: dict[str, str]) -> None:
    _add_players(8)

    resp = client.post("/heat/reshuffle", headers=headers)

    assert resp.status_code == 403


def test_reshuffle_in_fixed_mode_is_rejected(fixed_mode: None) -> None:
    resp = client.post("/heat/reshuffle", headers=ADMIN)

    assert resp.status_code == 400


# ── Advancing, fairness and forecast promotion ───────────────────────


def test_advance_promotes_the_forecast_unchanged_when_inputs_are_unchanged() -> None:
    _add_players(10)
    _set_tables(2)
    first = _heat()
    forecast = first["next_matchups"]
    forecast_sitting = first["next_sitting_out_player_ids"]
    _record_all(first)
    shuffle.set_rng(random.Random(31337))  # a fresh draw would differ

    second = _next_heat()

    assert second["current_heat"] == 2
    assert _lineup_signature(second["matchups"]) == _lineup_signature(forecast)
    assert second["sitting_out_player_ids"] == forecast_sitting
    assert all(not mu["recorded"] for mu in second["matchups"])


def test_advance_gives_priority_to_players_with_fewest_games() -> None:
    _add_players(6)
    first = _heat()
    sat_out = set(first["sitting_out_player_ids"])
    _record_all(first)

    second = _next_heat()

    assert sat_out <= _playing_ids(second["matchups"])


def test_advance_computes_a_fresh_forecast_for_the_following_heat() -> None:
    _add_players(10)
    _set_tables(2)
    first = _heat()
    _record_all(first)

    second = _next_heat()

    # Heat 3's forecast assumes heat 2 is played, so heat 2's sitters (1 game) lead it.
    assert set(second["sitting_out_player_ids"]) <= _playing_ids(second["next_matchups"])
    assert _lineup_signature(second["next_matchups"]) == _lineup_signature(_heat()["next_matchups"])


def test_advance_does_not_promote_when_the_active_set_changed() -> None:
    _add_players(10)
    _set_tables(2)
    first = _heat()
    forecast_players = _playing_ids(first["next_matchups"])
    _record_all(first)
    victim = next(iter(forecast_players))
    client.post(f"/players/{victim}/active", json={"active": False}, headers=ADMIN)

    second = _next_heat()

    assert victim not in _playing_ids(second["matchups"])
    assert victim not in second["sitting_out_player_ids"]


def test_advance_with_an_unrecorded_table_counts_those_players_as_not_having_played() -> None:
    _add_players(12)
    _set_tables(2)
    first = _heat()  # 8 play, 4 sit
    _score(first["matchups"][0])  # table 2 is never scored
    zero_games = _playing_ids([first["matchups"][1]]) | set(first["sitting_out_player_ids"])

    second = _next_heat()

    assert _playing_ids(second["matchups"]) == zero_games


def test_advance_across_many_heats_keeps_game_counts_within_one() -> None:
    ids = _add_players(10)
    _set_tables(2)

    heat = _heat()
    for _ in range(8):
        _record_all(heat)
        games = dict.fromkeys(ids, 0)
        for match in client.get("/matches").json():
            for pid in (*match["team1_player_ids"], *match["team2_player_ids"]):
                games[pid] += 1
        assert max(games.values()) - min(games.values()) <= 1
        heat = _next_heat()


def test_no_player_plays_three_heats_in_a_row_while_others_wait() -> None:
    ids = _add_players(9)  # one table: five players wait every heat
    streak = dict.fromkeys(ids, 0)

    heat = _heat()
    for _ in range(9):
        playing = _playing_ids(heat["matchups"])
        for pid in ids:
            streak[pid] = streak[pid] + 1 if pid in playing else 0
        assert max(streak.values()) <= 2
        _record_all(heat)
        heat = _next_heat()


def test_advance_handles_player_count_changing_mid_tournament() -> None:
    ids = _add_players(8)
    _set_tables(2)
    heat = _heat()
    _record_all(heat)
    heat = _next_heat()
    _record_all(heat)

    newcomers = _add_players(3, prefix="N")  # 11 active: two tables, three sit
    heat = _next_heat()

    assert len(heat["matchups"]) == 2
    assert len(heat["sitting_out_player_ids"]) == 3
    assert set(newcomers) <= _playing_ids(heat["matchups"])  # zero games: first in line

    for pid in ids[:5]:  # down to 6 active: one table, two sit
        client.post(f"/players/{pid}/active", json={"active": False}, headers=ADMIN)
    _record_all(heat)
    heat = _next_heat()

    assert len(heat["matchups"]) == 1
    assert len(heat["sitting_out_player_ids"]) == 2
    assert _playing_ids(heat["matchups"]).isdisjoint(ids[:5])


def test_odd_active_counts_always_seat_full_tables_only() -> None:
    _add_players(9)
    _set_tables(3)

    for _ in range(4):
        heat = _heat()
        assert len(heat["matchups"]) == 2
        assert len(heat["sitting_out_player_ids"]) == 1
        _record_all(heat)
        _next_heat()


# ── set_heat onto a heat with recorded games ─────────────────────────


def _played_signature(matches: list[dict[str, Any]]) -> dict[int, tuple[Any, ...]]:
    return {
        m["table"]: (
            m["team1_player_ids"],
            m["team2_player_ids"],
            m["team1_score"],
            m["team2_score"],
        )
        for m in matches
        if m["heat"] == 1
    }


def test_set_heat_back_onto_a_fully_played_heat_shows_the_games_that_were_played() -> None:
    _add_players(8)
    _set_tables(2)
    first = _heat()
    _record_all(first, 6, 2)
    _next_heat()
    shuffle.set_rng(random.Random(99))  # a redraw would differ from the played lineup

    resp = client.post("/heat/set", json={"heat": 1}, headers=ADMIN)

    assert resp.status_code == 200
    data = _heat()
    assert data["current_heat"] == 1
    assert _lineup_signature(data["matchups"]) == _lineup_signature(first["matchups"])
    assert all(mu["recorded"] for mu in data["matchups"])
    for mu in data["matchups"]:
        played = next(m for m in client.get("/matches").json() if m["table"] == mu["table"])
        assert (mu["team1_player_ids"], mu["team2_player_ids"]) == (
            played["team1_player_ids"],
            played["team2_player_ids"],
        )
        assert (mu["team1_score"], mu["team2_score"]) == (6, 2)


def test_set_heat_onto_a_partly_played_heat_keeps_played_tables_and_draws_only_the_rest() -> None:
    _add_players(12)
    _set_tables(2)
    first = _heat()
    scored = first["matchups"][0]
    assert _score(scored, 6, 1).status_code == 201
    _next_heat()
    shuffle.set_rng(random.Random(7))

    client.post("/heat/set", json={"heat": 1}, headers=ADMIN)
    data = _heat()

    recorded = [mu for mu in data["matchups"] if mu["recorded"]]
    pending = [mu for mu in data["matchups"] if not mu["recorded"]]
    assert len(recorded) == len(pending) == 1
    assert recorded[0]["table"] == scored["table"]
    assert recorded[0]["team1_player_ids"] == scored["team1_player_ids"]
    assert recorded[0]["team2_player_ids"] == scored["team2_player_ids"]
    assert pending[0]["table"] != scored["table"]
    seated = _playing_ids(recorded)
    assert seated.isdisjoint(_playing_ids(pending))
    assert seated.isdisjoint(data["sitting_out_player_ids"])
    assert len(_playing_ids(data["matchups"])) + len(data["sitting_out_player_ids"]) == 12


def test_set_heat_replay_does_not_attribute_a_score_to_players_who_did_not_play_it() -> None:
    ids = _add_players(8)
    _set_tables(2)
    first = _heat()
    _record_all(first, 6, 2)
    before = _played_signature(client.get("/matches").json())
    _next_heat()

    client.post("/heat/set", json={"heat": 1}, headers=ADMIN)
    data = _heat()

    shown = {
        mu["table"]: (
            mu["team1_player_ids"],
            mu["team2_player_ids"],
            mu["team1_score"],
            mu["team2_score"],
        )
        for mu in data["matchups"]
        if mu["recorded"]
    }
    assert shown == before
    assert _playing_ids(data["matchups"]) == set(ids)


def test_overlay_shows_a_match_with_different_players_as_its_own_row() -> None:
    _add_players(8)
    _set_tables(2)
    first = _heat()
    state = _get_heat_state()
    # Corrupt the stored lineup so table 1 no longer matches the recorded game.
    assert _score(first["matchups"][0]).status_code == 201
    swapped = [
        state.stored_matchups[0].model_copy(
            update={
                "team1_player_ids": state.stored_matchups[1].team1_player_ids,
                "team2_player_ids": state.stored_matchups[1].team2_player_ids,
            }
        ),
        state.stored_matchups[1],
    ]
    _save_heat_state(state.model_copy(update={"stored_matchups": swapped}))

    data = _heat()

    recorded = [mu for mu in data["matchups"] if mu["recorded"]]
    assert len(recorded) == 1
    assert recorded[0]["team1_player_ids"] == first["matchups"][0]["team1_player_ids"]
    assert len(data["matchups"]) == 3  # two slots + the orphaned recorded game


# ── GET /heat is read-only once a schedule is persisted ──────────────


class _StateWrites:
    """Counts upserts into the heat state container."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        container = get_state_container()
        self.count = 0
        original = container.upsert_item

        def _counting(body: dict[str, object], **kwargs: object) -> dict[str, object]:
            self.count += 1
            # FakeContainer.upsert_item is untyped here (the real container proxy returns Any).
            return original(body, **kwargs)  # pyright: ignore[reportUnknownVariableType]

        monkeypatch.setattr(container, "upsert_item", _counting)


def test_get_heat_does_not_write_once_lineup_and_forecast_are_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(10)
    _set_tables(2)
    _heat()  # fallback generation for the empty state
    writes = _StateWrites(monkeypatch)

    for _ in range(3):
        _heat()

    assert writes.count == 0


def test_advance_persists_lineup_and_forecast_so_the_first_get_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(10)
    _set_tables(2)
    _record_all(_heat())
    after_advance = _next_heat()
    writes = _StateWrites(monkeypatch)

    again = _heat()

    assert writes.count == 0
    assert _lineup_signature(again["matchups"]) == _lineup_signature(after_advance["matchups"])
    assert again["next_matchups"]


def test_reset_and_mode_switch_draw_the_lineup_at_the_write_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(8)
    _set_tables(2)
    _heat()

    assert client.post("/admin/reset-tournament", headers=ADMIN).status_code == 200
    state = _get_heat_state()
    assert state.stored_matchups
    assert state.forecast_key is not None

    assert client.post("/admin/mode", json={"mode": "fixed"}, headers=ADMIN).status_code == 200
    assert client.post("/admin/mode", json={"mode": "shuffled"}, headers=ADMIN).status_code == 200
    state = _get_heat_state()
    assert state.stored_matchups
    writes = _StateWrites(monkeypatch)
    _heat()
    assert writes.count == 0


def test_get_heat_fallback_keeps_a_concurrently_written_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tables(2)  # first, so no lineup is drawn yet when the players arrive
    _add_players(8)
    assert not _get_heat_state().stored_matchups
    injected = "2026-01-01T00:00:00+00:00"
    real_list_players = heat_schedule.list_players
    fired = False

    def _list_players_with_concurrent_write() -> list[Player]:
        nonlocal fired
        players = real_list_players()
        if not fired:
            fired = True  # the admin starts the timer after this poll read its state
            latest = _get_heat_state()
            _save_heat_state(latest.model_copy(update={"heat_timer_started_at": injected}))
        return players

    monkeypatch.setattr(heat_schedule, "list_players", _list_players_with_concurrent_write)

    data = _heat()

    assert fired
    state = _get_heat_state()
    assert data["timer_started_at"] == injected
    assert state.heat_timer_started_at == injected
    assert state.stored_matchups  # the fallback still stored its lineup


def test_forecast_is_computed_for_a_lineup_drawn_after_an_early_empty_poll() -> None:
    _set_tables(2)
    _heat()  # no players: an empty lineup and an empty forecast are stored
    _add_players(3)
    _heat()
    _add_players(5, prefix="Q")

    data = _heat()  # the lineup is drawn on this read

    assert len(data["matchups"]) == 2
    assert data["next_matchups"]
    state = _get_heat_state()
    assert state.forecast_key == shuffle.inputs_key(state, list_players(), list_matches())


def test_post_match_shuffled_names_the_scheduled_lineup_when_a_team2_player_is_on_team1() -> None:
    _add_players(4)
    matchup = _heat()["matchups"][0]

    resp = _score(
        matchup,
        team1_player_ids=[matchup["team1_player_ids"][0], matchup["team2_player_ids"][0]],
    )

    assert resp.status_code == 400
    assert "do not match the scheduled lineup" in resp.json()["detail"]


def test_get_heat_forecast_fallback_keeps_a_concurrently_written_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(10)
    _set_tables(2)
    _heat()
    _save_heat_state(_get_heat_state().model_copy(update={"forecast_key": None}))
    injected = "2026-01-01T00:00:00+00:00"
    real_list_matches = heat_schedule.list_matches
    fired = False

    def _list_matches_with_concurrent_write() -> list[MatchResult]:
        nonlocal fired
        matches = real_list_matches()
        if not fired:
            fired = True
            latest = _get_heat_state()
            _save_heat_state(latest.model_copy(update={"heat_timer_started_at": injected}))
        return matches

    monkeypatch.setattr(heat_schedule, "list_matches", _list_matches_with_concurrent_write)

    data = _heat()

    assert fired
    assert data["timer_started_at"] == injected
    state = _get_heat_state()
    assert state.heat_timer_started_at == injected
    assert state.forecast_key is not None
    assert state.next_matchups


def test_get_heat_persisted_lineup_wins_over_a_fresh_draw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_tables(2)  # first, so no lineup is drawn yet when the players arrive
    _add_players(12)
    state = _get_heat_state()
    assert not state.stored_matchups
    shuffle.set_rng(random.Random(1))
    winner = shuffle.generate_lineup(state, list_players(), [])
    shuffle.set_rng(random.Random(2026))
    loser = shuffle.generate_lineup(state, list_players(), [])
    assert _model_signature(winner.matchups) != _model_signature(loser.matchups)
    real_list_players = heat_schedule.list_players
    fired = False

    def _list_players_with_competing_draw() -> list[Player]:
        nonlocal fired
        players = real_list_players()
        if not fired:
            fired = True  # another phone persisted its draw while this poll was generating
            _save_heat_state(
                _get_heat_state().model_copy(
                    update={"stored_matchups": winner.matchups, "sitting_out": winner.sitting_out}
                )
            )
        return players

    monkeypatch.setattr(heat_schedule, "list_players", _list_players_with_competing_draw)
    shuffle.set_rng(random.Random(2026))  # this poll draws `loser`

    data = _heat()

    assert fired
    persisted = _get_heat_state()
    assert persisted.stored_matchups == winner.matchups
    assert _lineup_signature(data["matchups"]) == _model_signature(winner.matchups)
    assert data["sitting_out_player_ids"] == winner.sitting_out


def test_get_heat_loads_players_and_matches_once_per_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(10)
    _set_tables(2)
    _heat()
    _save_heat_state(_get_heat_state().model_copy(update={"forecast_key": None}))
    calls = {"players": 0, "matches": 0}
    real_players, real_matches = heat_schedule.list_players, heat_schedule.list_matches

    def _players() -> list[Player]:
        calls["players"] += 1
        return real_players()

    def _matches() -> list[MatchResult]:
        calls["matches"] += 1
        return real_matches()

    monkeypatch.setattr(heat_schedule, "list_players", _players)
    monkeypatch.setattr(heat_schedule, "list_matches", _matches)

    _heat()

    assert calls == {"players": 1, "matches": 1}


# ── Result filing, delete guard and knockout guard ───────────────────


def test_post_match_shuffled_files_the_result_under_the_state_heat_not_the_payload_heat() -> None:
    _add_players(4)
    _record_all(_heat())
    second = _next_heat()
    matchup = second["matchups"][0]
    payload = MatchCreate(
        team1_name=matchup["team1_name"],
        team2_name=matchup["team2_name"],
        team1_score=6,
        team2_score=3,
        heat=1,  # a stale heat read made by the route before the advance
        table=matchup["table"],
        team1_player_ids=matchup["team1_player_ids"],
        team2_player_ids=matchup["team2_player_ids"],
    )

    saved = insert_match(payload)

    assert saved.heat == 2
    with pytest.raises(DuplicateMatchError):
        insert_match(payload)


def test_delete_player_in_the_current_lineup_is_blocked_with_a_clear_message() -> None:
    _add_players(8)
    _set_tables(2)
    seated = _heat()["matchups"][0]["team1_player_ids"][0]

    resp = client.delete(f"/players/{seated}", headers=ADMIN)

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "current heat" in detail
    assert "inactive" in detail
    assert any(p["id"] == seated for p in client.get("/players").json())


def test_delete_player_sitting_out_is_allowed() -> None:
    _add_players(9)
    _set_tables(2)
    sitter = _heat()["sitting_out_player_ids"][0]

    resp = client.delete(f"/players/{sitter}", headers=ADMIN)

    assert resp.status_code == 200


def test_delete_player_after_setting_inactive_and_reshuffling_is_allowed() -> None:
    _add_players(9)
    _set_tables(2)
    seated = _heat()["matchups"][0]["team1_player_ids"][0]
    client.post(f"/players/{seated}/active", json={"active": False}, headers=ADMIN)
    assert client.post("/heat/reshuffle", headers=ADMIN).status_code == 200

    resp = client.delete(f"/players/{seated}", headers=ADMIN)

    assert resp.status_code == 200


def test_start_knockout_without_ranked_players_returns_400_with_the_reason() -> None:
    _add_players(8)

    resp = client.post("/admin/start-knockout", headers=ADMIN)

    assert resp.status_code == 400
    assert "at least 4 active players with an APPG" in resp.json()["detail"]
    assert _heat()["phase"] == "regular"
