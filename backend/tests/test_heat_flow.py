"""Cooldown, auto-advance and vote-to-start (shuffled mode)."""

from __future__ import annotations

import random
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal import heat, heat_flow, shuffle, votes
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
    _save_heat_state,  # pyright: ignore[reportPrivateUsage]
)
from beerpong_api.dal.players import create_player
from beerpong_api.db.client import get_state_container
from beerpong_api.db.models import HeatState, PlayerCreate
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}

NOT_SHUFFLED = "voting is only available in Shuffled Teams mode"


class Clock:
    """A movable server clock injected through ``heat_flow.utc_now``."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 8, 20, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(heat_flow, "utc_now", fake)
    return fake


@pytest.fixture(autouse=True)
def _seeded_rng() -> Iterator[None]:
    shuffle.set_rng(random.Random(7))
    yield
    shuffle.set_rng(random.Random())


def _add_players(count: int) -> list[str]:
    return [create_player(PlayerCreate(name=f"P{i:02d}")).id for i in range(count)]


def _heat() -> dict[str, Any]:
    resp = client.get("/heat")
    assert resp.status_code == 200
    return resp.json()


def _set_tables(count: int) -> None:
    assert client.post("/heat/tables", json={"count": count}, headers=ADMIN).status_code == 200


def _score(matchup: dict[str, Any], s1: int = 6, s2: int = 2) -> None:
    resp = client.post(
        "/matches",
        json={
            "team1_name": matchup["team1_name"],
            "team2_name": matchup["team2_name"],
            "team1_score": s1,
            "team2_score": s2,
            "table": matchup["table"],
            "team1_player_ids": matchup["team1_player_ids"],
            "team2_player_ids": matchup["team2_player_ids"],
        },
    )
    assert resp.status_code == 201, resp.text


def _score_all(heat: dict[str, Any]) -> None:
    for matchup in heat["matchups"]:
        if not matchup["recorded"]:
            _score(matchup)


def _vote(player_id: str, vote: bool = True) -> Any:
    return client.post("/heat/vote", json={"player_id": player_id, "vote": vote})


def _seated(heat: dict[str, Any]) -> list[str]:
    return [
        pid for mu in heat["matchups"] for pid in (*mu["team1_player_ids"], *mu["team2_player_ids"])
    ]


def _vote_documents() -> list[dict[str, Any]]:
    container = get_state_container()
    items: Any = container.query_items(query="SELECT * FROM c", enable_cross_partition_query=False)
    return [item for item in items if str(item.get("id", "")).startswith("vote:")]


def _finish_current_heat(count: int = 4) -> dict[str, Any]:
    """Seed ``count`` players on one table, score the heat and return the finished view."""
    _add_players(count)
    heat = _heat()
    _score_all(heat)
    return _heat()


# ── votes_required ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pct", "players", "expected"),
    [
        (50, 4, 2),
        (50, 8, 4),
        (51, 4, 3),
        (100, 4, 4),
        (1, 4, 2),  # floor of two votes
        (70, 10, 7),  # float 0.7 * 10 would round up to 8
        (30, 10, 3),
        (100, 2, 2),  # 2-player knockout heat
        (50, 2, 2),
        (1, 2, 2),
        (10, 1, 1),  # capped at the players in the heat
        (50, 0, 0),
    ],
)
def test_votes_required_for_threshold_and_heat_size_matches_formula(
    pct: int, players: int, expected: int
) -> None:
    assert heat_flow.votes_required_for(pct, players) == expected


# ── Cooldown ─────────────────────────────────────────────────────────


def test_last_table_scored_sets_cooldown_and_keeps_finished_heat_current(clock: Clock) -> None:
    _add_players(4)
    heat = _heat()
    assert heat["cooldown_ends_at"] is None

    _score_all(heat)
    data = _heat()

    assert data["current_heat"] == 1
    assert data["cooldown_ends_at"] == (clock.now + timedelta(seconds=60)).isoformat()
    assert all(mu["recorded"] for mu in data["matchups"])


def test_scoring_one_of_two_tables_does_not_start_the_cooldown(clock: Clock) -> None:
    _add_players(8)
    _set_tables(2)
    heat = _heat()
    assert len(heat["matchups"]) == 2

    _score(heat["matchups"][0])
    assert _heat()["cooldown_ends_at"] is None

    _score(heat["matchups"][1])
    assert _heat()["cooldown_ends_at"] is not None


def test_fixed_mode_never_starts_a_cooldown(clock: Clock, fixed_mode: None) -> None:
    for name in ("Alpha", "Bravo"):
        assert client.post("/teams", json={"name": name, "member_ids": []}, headers=ADMIN)
    assert _heat()["cooldown_ends_at"] is None
    assert _heat()["votes_required"] == 0


def test_deleting_a_score_during_cooldown_clears_the_cooldown(clock: Clock) -> None:
    _finish_current_heat()
    assert _heat()["cooldown_ends_at"] is not None
    match_id = client.get("/matches").json()[0]["id"]

    resp = client.delete(f"/matches/{match_id}", headers=ADMIN)

    assert resp.status_code == 200
    assert _heat()["cooldown_ends_at"] is None


# ── Auto-advance ─────────────────────────────────────────────────────


def test_poll_before_cooldown_ends_does_not_advance(clock: Clock) -> None:
    _finish_current_heat()
    clock.advance(59)

    data = _heat()

    assert data["current_heat"] == 1
    assert data["cooldown_ends_at"] is not None


def test_poll_after_cooldown_advances_once_and_promotes_the_forecast(clock: Clock) -> None:
    _add_players(9)
    heat = _heat()
    _score_all(heat)
    finished = _heat()
    forecast = [
        (mu["table"], mu["team1_player_ids"], mu["team2_player_ids"])
        for mu in finished["next_matchups"]
    ]
    assert forecast
    clock.advance(61)

    first = _heat()
    second = _heat()
    third = _heat()

    assert first["current_heat"] == 2
    assert [
        (mu["table"], mu["team1_player_ids"], mu["team2_player_ids"]) for mu in first["matchups"]
    ] == forecast
    assert first["cooldown_ends_at"] is None
    assert first["timer_started_at"] is None
    assert first["votes"] == []
    assert second["current_heat"] == third["current_heat"] == 2
    assert second["matchups"] == first["matchups"]


def test_auto_advance_clears_votes_and_the_new_heat_can_be_voted_on(clock: Clock) -> None:
    ids = _add_players(8)
    _set_tables(2)
    heat = _heat()
    assert _vote(_seated(heat)[0]).status_code == 200
    _score_all(heat)
    clock.advance(61)

    data = _heat()

    assert data["current_heat"] == 2
    assert data["votes"] == []
    assert _vote_documents() == []
    voter = _seated(data)[0]
    assert voter in ids
    assert _vote(voter).json()["votes"] == [voter]


def test_cooldown_start_clears_pending_votes(clock: Clock) -> None:
    _add_players(8)
    _set_tables(2)
    heat = _heat()
    assert _vote(_seated(heat)[0]).status_code == 200
    _score_all(heat)

    data = _heat()

    assert data["votes"] == []
    assert _vote_documents() == []


def test_concurrent_poll_during_advance_does_not_advance_twice(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish_current_heat()
    clock.advance(61)
    real_advance = heat_flow.advance_shuffled_state
    nested_polls: list[int] = []
    fired: list[bool] = []
    advanced_states: list[HeatState] = []

    def advance_with_rival_poll(*args: Any, **kwargs: Any) -> Any:
        advanced = real_advance(*args, **kwargs)
        advanced_states.append(advanced)
        if not fired:
            fired.append(True)
            # A second client polls between this one's read and its write and wins the race.
            nested_polls.append(client.get("/heat").json()["current_heat"])
        return advanced

    monkeypatch.setattr(heat_flow, "advance_shuffled_state", advance_with_rival_poll)
    real_save = heat._save_heat_state_if_unchanged  # pyright: ignore[reportPrivateUsage]
    saves: list[tuple[int, bool]] = []

    def spy_save(state: HeatState, etag: str | None) -> bool:
        saved = real_save(state, etag)
        # Only the advance writes; lineup / forecast persists use the same conditional save.
        if any(state is advanced for advanced in advanced_states):
            saves.append((state.current_heat, saved))
        return saved

    monkeypatch.setattr(heat, "_save_heat_state_if_unchanged", spy_save)

    data = _heat()

    assert nested_polls == [2]
    # Two pollers tried to write heat 2; the etag condition let exactly one through.
    assert sorted(saves) == [(2, False), (2, True)]
    assert data["current_heat"] == 2
    assert _get_heat_state().current_heat == 2


def test_poll_that_saw_an_older_heat_does_not_advance_a_newer_one(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish_current_heat()
    clock.advance(61)
    real_advance = heat_flow.advance_shuffled_state
    rivals: list[int] = []

    def advance_after_heat_moved_on(*args: Any, **kwargs: Any) -> Any:
        advanced = real_advance(*args, **kwargs)
        if not rivals:
            # Meanwhile the tournament moved to heat 2, whose cooldown is already due as well.
            latest = _get_heat_state()
            past = (clock.now - timedelta(seconds=1)).isoformat()
            _save_heat_state(
                latest.model_copy(update={"current_heat": 2, "cooldown_ends_at": past})
            )
            rivals.append(2)
        return advanced

    monkeypatch.setattr(heat_flow, "advance_shuffled_state", advance_after_heat_moved_on)

    assert heat_flow.auto_advance_if_due() is False
    assert _get_heat_state().current_heat == 2


def test_cooldown_does_not_advance_outside_the_regular_phase(clock: Clock) -> None:
    _finish_current_heat()
    state = _get_heat_state()
    _save_heat_state(state.model_copy(update={"phase": "semifinals"}))
    clock.advance(600)

    assert _heat()["current_heat"] == 1
    assert heat_flow.auto_advance_if_due() is False


def test_fixed_mode_poll_never_advances(clock: Clock, fixed_mode: None) -> None:
    state = _get_heat_state()
    _save_heat_state(
        state.model_copy(
            update={"cooldown_ends_at": (clock.now - timedelta(seconds=5)).isoformat()}
        )
    )

    assert _heat()["current_heat"] == 1


# ── Voting: validation ───────────────────────────────────────────────


def test_vote_in_fixed_mode_returns_400(fixed_mode: None) -> None:
    resp = _vote("anyone")

    assert resp.status_code == 400
    assert resp.json()["detail"] == NOT_SHUFFLED


def test_vote_unknown_player_returns_404() -> None:
    _add_players(4)

    assert _vote("no-such-player").status_code == 404


def test_vote_by_player_not_in_current_heat_returns_400() -> None:
    _add_players(5)  # four seat, one sits out
    heat = _heat()
    sitter = heat["sitting_out_player_ids"][0]

    resp = _vote(sitter)

    assert resp.status_code == 400
    assert _vote_documents() == []


def test_vote_during_cooldown_returns_400(clock: Clock) -> None:
    heat = _finish_current_heat()

    resp = _vote(_seated(heat)[0])

    assert resp.status_code == 400
    assert "cooling down" in resp.json()["detail"]
    assert _vote_documents() == []


def test_vote_payload_requires_a_boolean() -> None:
    ids = _add_players(4)

    assert client.post("/heat/vote", json={"player_id": ids[0]}).status_code == 422


# ── Voting: rules ────────────────────────────────────────────────────


def test_votes_are_listed_once_per_player_and_can_be_withdrawn() -> None:
    _add_players(8)
    _set_tables(2)  # 8 players at 50% -> 4 votes needed
    heat = _heat()
    a, b, c = _seated(heat)[:3]

    assert _vote(a).json()["votes"] == [a]
    assert _vote(a).json()["votes"] == [a]  # a second vote from the same player counts once
    assert _vote(b).json()["votes"] == [a, b]
    assert _vote(c).json()["votes_required"] == 4
    data = _vote(a, vote=False).json()

    assert data["votes"] == [b, c]
    assert data["timer_started_at"] is None
    assert len(_vote_documents()) == 2


def test_withdrawing_a_vote_that_was_never_cast_is_a_no_op() -> None:
    _add_players(4)
    player = _seated(_heat())[0]

    resp = _vote(player, vote=False)

    assert resp.status_code == 200
    assert resp.json()["votes"] == []


def test_deciding_vote_starts_the_timer_like_start_timer(clock: Clock) -> None:
    _add_players(4)  # 50% of 4 -> 2 votes
    a, b, c, _d = _seated(_heat())

    first = _vote(a).json()
    deciding = _vote(b).json()
    late = _vote(c).json()
    again = _vote(b).json()

    assert first["timer_started_at"] is None
    assert first["votes_required"] == 2
    expected = (clock.now + timedelta(seconds=6)).isoformat()
    assert deciding["timer_started_at"] == expected
    # Further votes are ignored: not recorded, timer untouched.
    assert late["votes"] == [a, b]
    assert late["timer_started_at"] == expected
    assert again["timer_started_at"] == expected
    assert len(_vote_documents()) == 2


def test_vote_threshold_setting_drives_votes_required() -> None:
    _add_players(8)
    _set_tables(2)
    assert client.post("/heat/vote-threshold", json={"pct": 100}, headers=ADMIN).status_code == 200
    heat = _heat()

    assert heat["votes_required"] == 8
    for pid in _seated(heat)[:7]:
        assert _vote(pid).json()["timer_started_at"] is None
    assert _vote(_seated(heat)[7]).json()["timer_started_at"] is not None


def test_two_player_heat_needs_both_votes() -> None:
    """Knockout heats are 1v1: the rules are generic over the players in the heat."""
    ids = _add_players(4)
    _heat()  # the first read draws and stores the lineup
    state = _get_heat_state()
    matchup = state.stored_matchups[0].model_copy(
        update={"team1_player_ids": [ids[0]], "team2_player_ids": [ids[1]]}
    )
    _save_heat_state(state.model_copy(update={"stored_matchups": [matchup]}))

    assert _vote(ids[0]).json()["votes_required"] == 2
    assert _vote(ids[0]).json()["timer_started_at"] is None
    assert _vote(ids[1]).json()["timer_started_at"] is not None
    assert _vote(ids[2]).status_code == 400


# ── Voting: storage and concurrency ──────────────────────────────────


def test_votes_are_stored_as_separate_documents_not_in_heat_state() -> None:
    _add_players(8)
    _set_tables(2)
    a, b = _seated(_heat())[:2]

    _vote(a)
    _vote(b)

    assert {d["id"] for d in _vote_documents()} == {f"vote:1:{a}", f"vote:1:{b}"}
    stored: Any = get_state_container().query_items(
        query="SELECT * FROM c", enable_cross_partition_query=False
    )
    heat_doc = next(item for item in stored if item["id"] == "heat_state")
    assert "votes" not in heat_doc


def test_interleaved_votes_are_both_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _add_players(8)
    _set_tables(2)
    a, b = _seated(_heat())[:2]
    real_put = votes.put_vote
    nested: list[int] = []
    fired: list[bool] = []

    def put_with_rival(heat: int, player_id: str) -> None:
        if not fired:
            fired.append(True)
            nested.append(_vote(b).status_code)  # b's vote lands while a's is in flight
        real_put(heat, player_id)

    monkeypatch.setattr(votes, "put_vote", put_with_rival)

    data = _vote(a).json()

    assert nested == [200]
    assert sorted(data["votes"]) == sorted([a, b])


def test_interleaved_deciding_votes_start_the_timer_once(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_players(4)
    a, b, c, _d = _seated(_heat())
    _vote(a)
    real_timer = heat_flow.timer_start_iso
    started: list[str] = []
    nested: list[int] = []
    fired: list[bool] = []

    def timer_with_rival() -> str:
        if not fired:
            fired.append(True)
            nested.append(_vote(c).status_code)  # c also casts a deciding vote mid-write
            clock.advance(1)
        stamp = real_timer()
        started.append(stamp)
        return stamp

    monkeypatch.setattr(heat_flow, "timer_start_iso", timer_with_rival)

    _vote(b)

    assert nested == [200]
    # c's write landed first; b's conditional write lost the race and re-checked the guard.
    assert _get_heat_state().heat_timer_started_at == started[0]
    assert len(started) == 2


# ── Admin overrides ──────────────────────────────────────────────────


def test_start_next_during_cooldown_clears_cooldown_and_votes(clock: Clock) -> None:
    _finish_current_heat()
    assert _heat()["cooldown_ends_at"] is not None

    resp = client.post("/heat/start-next", headers=ADMIN)

    assert resp.status_code == 200
    data = resp.json()
    assert data["current_heat"] == 2
    assert data["cooldown_ends_at"] is None
    # The cooldown is gone, so a later poll must not skip another heat.
    clock.advance(600)
    assert _heat()["current_heat"] == 2


def test_start_next_clears_votes() -> None:
    _add_players(8)
    _set_tables(2)
    assert _vote(_seated(_heat())[0]).status_code == 200

    data = client.post("/heat/start-next", headers=ADMIN).json()

    assert data["votes"] == []
    assert _vote_documents() == []


def test_set_heat_clears_cooldown_and_votes(clock: Clock) -> None:
    _finish_current_heat()
    state = _get_heat_state()
    assert state.cooldown_ends_at is not None
    votes.put_vote(1, "ghost")

    data = client.post("/heat/set", json={"heat": 3}, headers=ADMIN).json()

    assert data["current_heat"] == 3
    assert data["cooldown_ends_at"] is None
    assert _vote_documents() == []


def test_reshuffle_clears_votes() -> None:
    _add_players(8)
    _set_tables(2)
    assert _vote(_seated(_heat())[0]).status_code == 200

    resp = client.post("/heat/reshuffle", headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json()["votes"] == []
    assert _vote_documents() == []


def test_reset_tournament_clears_cooldown_and_votes(clock: Clock) -> None:
    _finish_current_heat()
    votes.put_vote(1, "ghost")

    assert client.post("/admin/reset-tournament", headers=ADMIN).status_code == 200

    data = _heat()
    assert data["cooldown_ends_at"] is None
    assert data["current_heat"] == 1
    assert _vote_documents() == []


def test_mode_switch_clears_votes() -> None:
    _add_players(4)
    assert _vote(_seated(_heat())[0]).status_code == 200

    resp = client.post("/admin/mode", json={"mode": "shuffled"}, headers=ADMIN)

    assert resp.status_code == 200
    assert _vote_documents() == []


def test_admin_start_timer_still_works_in_shuffled_mode(clock: Clock) -> None:
    _add_players(4)

    resp = client.post("/heat/start-timer", headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json()["timer_started_at"] == (clock.now + timedelta(seconds=6)).isoformat()


# ── cooldown_suppressed_heat (set_heat marker) ───────────────────────


def _rewind_onto_finished_heat(clock: Clock) -> None:
    """Finish heat 1, advance to heat 2, then rewind the admin way onto the scored heat 1."""
    _finish_current_heat()
    assert client.post("/heat/start-next", headers=ADMIN).status_code == 200
    assert client.post("/heat/set", json={"heat": 1}, headers=ADMIN).status_code == 200
    assert _get_heat_state().cooldown_suppressed_heat == 1


def test_set_heat_onto_a_fully_scored_heat_sets_the_suppression_marker(clock: Clock) -> None:
    _rewind_onto_finished_heat(clock)

    data = _heat()

    assert data["cooldown_ends_at"] is None  # the poll must not self-heal a cooldown here
    assert data["current_heat"] == 1


@pytest.mark.parametrize("target", [1, 7])
def test_set_heat_onto_an_unscored_heat_leaves_no_suppression_marker(
    clock: Clock, target: int
) -> None:
    _add_players(4)
    _heat()  # draw the lineup; nothing is scored

    assert client.post("/heat/set", json={"heat": target}, headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None


def test_set_heat_onto_a_partly_scored_heat_leaves_no_suppression_marker(clock: Clock) -> None:
    _add_players(8)
    _set_tables(2)
    heat = _heat()
    _score(heat["matchups"][0])  # one of two tables

    assert client.post("/heat/set", json={"heat": 1}, headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None


def test_set_heat_clears_a_marker_left_on_an_earlier_heat(clock: Clock) -> None:
    _rewind_onto_finished_heat(clock)

    assert client.post("/heat/set", json={"heat": 5}, headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None


def test_reset_clears_the_suppression_marker(clock: Clock) -> None:
    _rewind_onto_finished_heat(clock)

    assert client.post("/admin/reset-tournament", headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None


def test_advance_clears_the_suppression_marker(clock: Clock) -> None:
    _rewind_onto_finished_heat(clock)

    assert client.post("/heat/start-next", headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None


def test_mode_switch_clears_the_suppression_marker(clock: Clock) -> None:
    _rewind_onto_finished_heat(clock)

    assert client.post("/admin/mode", json={"mode": "shuffled"}, headers=ADMIN).status_code == 200

    assert _get_heat_state().cooldown_suppressed_heat is None
