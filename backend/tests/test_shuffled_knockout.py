"""Shuffled-mode 1v1 knockout: gate, seeding, bracket per table count, scoring, completion."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal import heat_flow, knockout, shuffle
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
    set_appg_min_games,
)
from beerpong_api.dal.players import create_player
from beerpong_api.db.client import get_container
from beerpong_api.db.models import MatchResult, PlayerCreate
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}

TIE_MESSAGE = "Knockout matches cannot end in a tie — play sudden death until someone scores."
NAMES = ("Ann", "Ben", "Cal", "Dee", "Eli", "Fay")


@pytest.fixture(autouse=True)
def _seeded_rng() -> Iterator[None]:
    shuffle.set_rng(random.Random(11))
    yield
    shuffle.set_rng(random.Random())


# ── Helpers ──────────────────────────────────────────────────────────


def _insert_regular(team1: list[str], team2: list[str], s1: int, s2: int, heat: int = 1) -> None:
    match = MatchResult(
        team1_name="A",
        team2_name="B",
        team1_score=s1,
        team2_score=s2,
        heat=heat,
        table=1,
        team1_player_ids=team1,
        team2_player_ids=team2,
    )
    get_container().upsert_item(match.model_dump(by_alias=True))  # pyright: ignore[reportUnknownMemberType]


def _ranked_players(tables: int = 1) -> dict[str, str]:
    """Six players whose ranking is Ann, Ben, Cal, Dee, then Eli / Fay (no knockout seat).

    APPG after the two games below (minimum 1 game): Ann 7, Ben 7 (fewer points), Cal 4,
    Dee 1, Eli -1, Fay -1. Game counts differ (Ann and Cal played twice).
    """
    ids = {name: create_player(PlayerCreate(name=name)).id for name in NAMES}
    set_appg_min_games(1)
    assert client.post("/heat/tables", json={"count": tables}, headers=ADMIN).status_code == 200
    _insert_regular([ids["Ann"], ids["Ben"]], [ids["Cal"], ids["Dee"]], 6, 2)
    _insert_regular([ids["Ann"], ids["Cal"]], [ids["Eli"], ids["Fay"]], 6, 0)
    return ids


def _heat() -> dict[str, Any]:
    resp = client.get("/heat")
    assert resp.status_code == 200
    return resp.json()


def _start() -> dict[str, Any]:
    resp = client.post("/admin/start-knockout", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _advance() -> Any:
    return client.post("/heat/start-next", headers=ADMIN)


def _payload(matchup: dict[str, Any], s1: int, s2: int, **overrides: Any) -> dict[str, Any]:
    return {
        "team1_name": matchup["team1_name"],
        "team2_name": matchup["team2_name"],
        "team1_score": s1,
        "team2_score": s2,
        "table": matchup["table"],
        "team1_player_ids": matchup["team1_player_ids"],
        "team2_player_ids": matchup["team2_player_ids"],
        **overrides,
    }


def _score(matchup: dict[str, Any], s1: int = 6, s2: int = 2, **overrides: Any) -> Any:
    return client.post("/matches", json=_payload(matchup, s1, s2, **overrides))


def _score_ok(matchup: dict[str, Any], s1: int = 6, s2: int = 2) -> None:
    resp = _score(matchup, s1, s2)
    assert resp.status_code == 201, resp.text


def _vote(player_id: str, vote: bool = True) -> Any:
    return client.post("/heat/vote", json={"player_id": player_id, "vote": vote})


def _names(matchup: dict[str, Any]) -> tuple[str, str]:
    return matchup["team1_name"], matchup["team2_name"]


# ── Gate: eligibility, reason, warning ───────────────────────────────


def test_knockout_gate_with_fewer_than_four_eligible_players_blocks_start_with_a_reason() -> None:
    ids = {name: create_player(PlayerCreate(name=name)).id for name in NAMES[:3]}
    set_appg_min_games(1)
    _insert_regular([ids["Ann"], ids["Ben"]], [ids["Cal"]], 6, 2)

    info = _heat()
    resp = client.post("/admin/start-knockout", headers=ADMIN)

    assert info["knockout_allowed"] is False
    assert info["knockout_blocked_reason"] is not None
    assert "at least 4" in info["knockout_blocked_reason"]
    assert resp.status_code == 400
    assert resp.json()["detail"] == info["knockout_blocked_reason"]
    assert _heat()["phase"] == "regular"


def test_knockout_gate_ignores_players_without_an_appg() -> None:
    _ranked_players()
    set_appg_min_games(2)  # only Ann and Cal reach two games

    info = _heat()

    assert info["knockout_allowed"] is False
    assert "only 2 qualify" in info["knockout_blocked_reason"]


def test_knockout_gate_ignores_inactive_players_and_seeds_the_next_in_line() -> None:
    ids = _ranked_players()
    # Dee is 4th of the five ranked players; Ann (rank 1) is switched off, Eli takes the seat.
    client.post(f"/players/{ids['Ann']}/active", json={"active": False}, headers=ADMIN)

    started = _start()

    assert started["knockout_seeds"] == ["Ben", "Cal", "Dee", "Eli"]
    assert started["knockout_seed_player_ids"] == [ids[n] for n in ("Ben", "Cal", "Dee", "Eli")]


def test_knockout_gate_allows_start_with_unequal_game_counts_and_warns() -> None:
    _ranked_players()

    info = _heat()

    assert info["knockout_allowed"] is True
    assert info["knockout_blocked_reason"] is None
    assert info["knockout_warning"] is not None
    assert "same number of games" in info["knockout_warning"]
    assert client.post("/admin/start-knockout", headers=ADMIN).status_code == 200


def test_knockout_warning_is_absent_when_every_active_player_has_the_same_games() -> None:
    ids = {name: create_player(PlayerCreate(name=name)).id for name in NAMES[:4]}
    set_appg_min_games(1)
    _insert_regular([ids["Ann"], ids["Ben"]], [ids["Cal"], ids["Dee"]], 6, 2)

    info = _heat()

    assert info["knockout_allowed"] is True
    assert info["knockout_warning"] is None


def test_knockout_gate_is_closed_once_the_knockout_has_started() -> None:
    _ranked_players()
    _start()

    info = _heat()

    assert info["knockout_allowed"] is False
    assert info["knockout_warning"] is None
    resp = client.post("/admin/start-knockout", headers=ADMIN)
    assert resp.status_code == 400
    assert resp.json()["detail"] == knockout.ALREADY_STARTED_MESSAGE


# ── Seeding and bracket shape ────────────────────────────────────────


def test_start_knockout_two_tables_seeds_top_four_into_one_heat_of_one_v_one_games() -> None:
    ids = _ranked_players(tables=2)
    regular_heat = _heat()["current_heat"]

    data = _start()

    assert data["phase"] == "semifinals"
    assert data["current_heat"] == regular_heat + 1
    assert data["knockout_seeds"] == ["Ann", "Ben", "Cal", "Dee"]
    assert data["knockout_seed_player_ids"] == [ids[n] for n in ("Ann", "Ben", "Cal", "Dee")]
    sf1, sf2 = data["matchups"]
    assert _names(sf1) == ("Ann", "Dee")  # seed 1 vs seed 4
    assert _names(sf2) == ("Ben", "Cal")  # seed 2 vs seed 3
    assert (sf1["table"], sf2["table"]) == (1, 2)
    assert sf1["team1_player_ids"] == [ids["Ann"]]
    assert sf1["team2_player_ids"] == [ids["Dee"]]
    assert sf2["team1_player_ids"] == [ids["Ben"]]
    assert sf2["team2_player_ids"] == [ids["Cal"]]
    assert data["next_matchups"] == []
    assert data["teams_sitting_out"] == []
    assert data["cooldown_ends_at"] is None


def test_start_knockout_one_table_plays_the_first_semifinal_alone() -> None:
    ids = _ranked_players(tables=1)

    data = _start()

    assert [_names(mu) for mu in data["matchups"]] == [("Ann", "Dee")]
    assert data["matchups"][0]["table"] == 1
    assert [_names(mu) for mu in data["next_matchups"]] == [("Ben", "Cal")]
    assert data["next_matchups"][0]["team1_player_ids"] == [ids["Ben"]]
    assert data["next_matchups"][0]["team2_player_ids"] == [ids["Cal"]]
    assert _get_heat_state().knockout_pending[0].team1_name == "Ben"


def test_start_knockout_clears_the_forecast_votes_timer_and_cooldown() -> None:
    _ranked_players(tables=2)
    regular = _heat()
    assert regular["matchups"], "a regular lineup exists before the knockout"
    _vote(regular["matchups"][0]["team1_player_ids"][0])
    client.post("/heat/start-timer", headers=ADMIN)

    data = _start()

    assert data["votes"] == []
    assert data["timer_started_at"] is None
    assert data["cooldown_ends_at"] is None
    assert data["next_matchups"] == []
    assert data["next_sitting_out"] == []


# ── Single-table bracket: SF1 heat, SF2 heat, Final heat ─────────────


def test_one_table_bracket_runs_sf1_then_sf2_then_final_and_crowns_a_champion() -> None:
    ids = _ranked_players(tables=1)
    started = _start()
    sf1_heat = started["current_heat"]

    _score_ok(started["matchups"][0], 6, 3)  # Ann beats Dee
    to_sf2 = _advance()
    assert to_sf2.status_code == 200
    sf2 = to_sf2.json()
    assert (sf2["phase"], sf2["current_heat"]) == ("semifinals", sf1_heat + 1)
    assert [_names(mu) for mu in sf2["matchups"]] == [("Ben", "Cal")]
    assert sf2["matchups"][0]["table"] == 1
    assert sf2["next_matchups"] == []

    _score_ok(sf2["matchups"][0], 2, 6)  # Cal beats Ben
    to_final = _advance()
    assert to_final.status_code == 200
    final = to_final.json()
    assert (final["phase"], final["current_heat"]) == ("finals", sf1_heat + 2)
    assert [_names(mu) for mu in final["matchups"]] == [("Ann", "Cal")]  # SF1 winner v SF2 winner
    assert final["matchups"][0]["team1_player_ids"] == [ids["Ann"]]
    assert final["matchups"][0]["team2_player_ids"] == [ids["Cal"]]
    assert final["champion"] is None

    _score_ok(final["matchups"][0], 4, 6)  # Cal wins the Final

    done = _heat()
    assert done["phase"] == "complete"
    assert done["frozen"] is True
    assert done["champion"] == "Cal"
    assert done["champion_player_id"] == ids["Cal"]


def test_one_table_bracket_will_not_advance_before_the_semifinal_is_recorded() -> None:
    _ranked_players(tables=1)
    _start()

    resp = _advance()

    assert resp.status_code == 400
    assert "Semi-final" in resp.json()["detail"]
    assert _heat()["phase"] == "semifinals"


# ── Multi-table bracket: both semi-finals in one heat ────────────────


def test_two_table_bracket_needs_both_semifinals_then_builds_the_final_from_the_winners() -> None:
    ids = _ranked_players(tables=2)
    started = _start()
    sf1, sf2 = started["matchups"]
    _score_ok(sf1, 6, 1)  # Ann beats Dee

    blocked = _advance()
    assert blocked.status_code == 400
    assert "Both Semi-final matches" in blocked.json()["detail"]

    _score_ok(sf2, 5, 6)  # Cal beats Ben
    advanced = _advance()

    assert advanced.status_code == 200
    final = advanced.json()
    assert final["phase"] == "finals"
    assert final["current_heat"] == started["current_heat"] + 1
    assert [_names(mu) for mu in final["matchups"]] == [("Ann", "Cal")]
    assert final["matchups"][0]["table"] == 1
    assert final["matchups"][0]["team1_player_ids"] == [ids["Ann"]]


def test_final_keeps_the_sf1_winner_on_side_one_even_when_the_lower_seed_wins() -> None:
    ids = _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1, 2, 6)  # Dee (seed 4) upsets Ann
    _score_ok(sf2, 6, 2)  # Ben beats Cal

    final = _advance().json()["matchups"][0]

    assert (final["team1_player_ids"], final["team2_player_ids"]) == ([ids["Dee"]], [ids["Ben"]])
    assert _names(final) == ("Dee", "Ben")


def test_advance_past_the_final_is_rejected() -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1)
    _score_ok(sf2)
    final = _advance().json()["matchups"][0]

    at_final = _advance()
    _score_ok(final)
    complete = _advance()

    assert at_final.status_code == complete.status_code == 400
    assert complete.json()["detail"] == "Tournament bracket is already at the final stage"


# ── Scoring rules ────────────────────────────────────────────────────


def test_tied_semifinal_score_is_rejected_with_the_sudden_death_message() -> None:
    _ranked_players()
    sf1 = _start()["matchups"][0]

    resp = _score(sf1, 4, 4)

    assert resp.status_code == 400
    assert resp.json()["detail"] == TIE_MESSAGE
    assert _heat()["matchups"][0]["recorded"] is False


def test_tied_final_score_is_rejected_and_the_tournament_stays_open() -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1)
    _score_ok(sf2)
    final = _advance().json()["matchups"][0]

    resp = _score(final, 3, 3)

    assert resp.status_code == 400
    assert resp.json()["detail"] == TIE_MESSAGE
    state = _heat()
    assert (state["phase"], state["frozen"], state["champion"]) == ("finals", False, None)


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        (
            "swapped sides",
            lambda p: {
                **p,
                "team1_player_ids": p["team2_player_ids"],
                "team2_player_ids": p["team1_player_ids"],
            },
        ),
        ("a stranger", lambda p: {**p, "team1_player_ids": ["not-a-player"]}),
        ("a duplicated id", lambda p: {**p, "team1_player_ids": p["team1_player_ids"] * 2}),
        ("a missing id", lambda p: {**p, "team2_player_ids": []}),
        ("an extra id", lambda p: {**p, "team1_player_ids": [*p["team1_player_ids"], "x"]}),
        ("the wrong table", lambda p: {**p, "table": 2}),
        ("no table", lambda p: {**p, "table": None}),
    ],
)
def test_knockout_score_is_validated_against_the_stored_one_v_one_lineup(
    label: str, mutate: Any
) -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]

    resp = client.post("/matches", json=mutate(_payload(sf1, 6, 2)))

    assert resp.status_code == 400, label
    assert _heat()["matchups"][0]["recorded"] is False


def test_knockout_score_cannot_be_recorded_twice_for_the_same_table() -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    _score_ok(sf1)

    resp = _score(sf1, 6, 5)

    assert resp.status_code == 400
    assert "already been submitted" in resp.json()["detail"]


def test_knockout_matches_are_stamped_with_their_phase_and_the_players_names() -> None:
    ids = _ranked_players(tables=1)
    started = _start()
    _score_ok(started["matchups"][0], 6, 3)
    sf2 = _advance().json()["matchups"][0]
    _score_ok(sf2, 6, 3)
    final = _advance().json()["matchups"][0]
    _score_ok(final, 6, 3)

    matches = [m for m in client.get("/matches").json() if m["phase"] != "regular"]

    assert sorted(m["phase"] for m in matches) == ["finals", "semifinals", "semifinals"]
    assert all(len(m["team1_player_ids"]) == len(m["team2_player_ids"]) == 1 for m in matches)
    assert {m["team1_name"] for m in matches} == {"Ann", "Ben"}
    assert ids["Ann"] in {pid for m in matches for pid in m["team1_player_ids"]}


def test_knockout_matches_are_excluded_from_the_player_leaderboard() -> None:
    _ranked_players(tables=1)
    started = _start()
    before = client.get("/leaderboard/players").json()

    _score_ok(started["matchups"][0], 6, 0)
    sf2 = _advance().json()["matchups"][0]
    _score_ok(sf2, 6, 0)
    final = _advance().json()["matchups"][0]
    _score_ok(final, 6, 0)

    assert client.get("/leaderboard/players").json() == before


# ── Votes and cooldown in knockout heats ─────────────────────────────


def test_knockout_heat_needs_both_players_to_vote_and_the_timer_then_starts() -> None:
    ids = _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    first, second = sf1["team1_player_ids"][0], sf1["team2_player_ids"][0]

    after_first = _vote(first)
    stranger = _vote(ids["Ben"])  # seated in SF2, not in this heat
    after_second = _vote(second)

    assert after_first.json()["votes_required"] == 2
    assert after_first.json()["timer_started_at"] is None
    assert stranger.status_code == 400
    assert after_second.json()["timer_started_at"] is not None


def test_knockout_advance_clears_votes_and_the_timer_for_the_next_heat() -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    for pid in (sf1["team1_player_ids"][0], sf1["team2_player_ids"][0]):
        _vote(pid)
    assert _heat()["timer_started_at"] is not None
    _score_ok(sf1)

    sf2 = _advance().json()

    assert sf2["votes"] == []
    assert sf2["timer_started_at"] is None
    assert sf2["votes_required"] == 2


def test_knockout_has_no_cooldown_and_a_poll_never_advances_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    _score_ok(sf1)
    far_future = datetime(2099, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(heat_flow, "utc_now", lambda: far_future)

    polled = _heat()

    assert polled["cooldown_ends_at"] is None
    assert polled["phase"] == "semifinals"
    assert [_names(mu) for mu in polled["matchups"]] == [("Ann", "Dee")]


# ── Completion ───────────────────────────────────────────────────────


def test_recorded_final_freezes_the_tournament_and_names_the_single_player_champion() -> None:
    ids = _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1, 6, 1)
    _score_ok(sf2, 6, 1)
    final = _advance().json()["matchups"][0]

    _score_ok(final, 6, 5)

    done = _heat()
    assert (done["phase"], done["frozen"]) == ("complete", True)
    assert done["champion"] == "Ann"
    assert done["champion_player_id"] == ids["Ann"]
    assert done["matchups"][0]["winner"] == "Ann"
    assert client.post("/matches", json=_payload(final, 6, 1)).status_code == 400  # frozen


def test_a_final_whose_completing_write_was_lost_is_completed_by_the_next_poll() -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1)
    _score_ok(sf2)
    final = _advance().json()["matchups"][0]
    state = _get_heat_state()
    # The Final is stored but the freeze never landed (as after a lost conditional write).
    get_container().upsert_item(  # pyright: ignore[reportUnknownMemberType]
        MatchResult(
            team1_name=final["team1_name"],
            team2_name=final["team2_name"],
            team1_score=6,
            team2_score=1,
            heat=state.current_heat,
            phase="finals",
            table=1,
            team1_player_ids=final["team1_player_ids"],
            team2_player_ids=final["team2_player_ids"],
        ).model_dump(by_alias=True)
    )
    assert _get_heat_state().phase == "finals"

    polled = _heat()

    assert (polled["phase"], polled["frozen"], polled["champion"]) == ("complete", True, "Ann")
    assert knockout.complete_if_final_recorded(raise_on_conflict=True) is False  # idempotent


# ── Rollback and reset ───────────────────────────────────────────────


@pytest.mark.parametrize("stage", ["semifinals", "finals", "complete"])
def test_set_heat_out_of_a_knockout_phase_rolls_back_to_the_regular_phase(stage: str) -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    if stage != "semifinals":
        _score_ok(sf1)
        _score_ok(sf2)
        final = _advance().json()["matchups"][0]
        if stage == "complete":
            _score_ok(final)

    resp = client.post("/heat/set", json={"heat": 1}, headers=ADMIN)

    assert resp.status_code == 200
    data = resp.json()
    assert data["phase"] == "regular"
    assert data["current_heat"] == 1
    assert data["frozen"] is False
    assert data["knockout_seeds"] == []
    assert data["knockout_seed_player_ids"] == []
    assert data["matchups"], "the regular lineup is drawn again"
    assert all(m["phase"] == "regular" for m in client.get("/matches").json())
    assert _get_heat_state().knockout_pending == []
    assert data["champion"] is None
    assert data["knockout_allowed"] is True  # the bracket can be started again


def test_set_heat_rollback_from_a_one_table_bracket_drops_the_pending_semifinal() -> None:
    _ranked_players(tables=1)
    _start()
    assert _get_heat_state().knockout_pending

    client.post("/heat/set", json={"heat": 1}, headers=ADMIN)

    state = _get_heat_state()
    assert (state.phase, state.knockout_pending, state.knockout_seed_player_ids) == (
        "regular",
        [],
        [],
    )


def test_reset_tournament_clears_every_shuffled_knockout_field() -> None:
    _ranked_players(tables=1)
    _start()

    assert client.post("/admin/reset-tournament", headers=ADMIN).status_code == 200

    state = _get_heat_state()
    assert state.phase == "regular"
    assert state.knockout_seeds == []
    assert state.knockout_seed_player_ids == []
    assert state.knockout_pending == []


# ── Fixed mode is untouched ──────────────────────────────────────────


def test_fixed_mode_heat_info_carries_no_shuffled_knockout_fields(fixed_mode: None) -> None:
    info = _heat()

    assert info["mode"] == "fixed"
    assert info["knockout_warning"] is None
    assert info["knockout_blocked_reason"] is None
    assert info["knockout_seed_player_ids"] == []
    assert info["champion"] is None
    assert info["champion_player_id"] is None
