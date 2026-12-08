"""Heat flow: stale cooldowns, lost writes, self-healing and knockout-shaped voting.

Companion to ``test_heat_flow.py`` (same helpers); these tests pin the review hardening:
auto-advance needs the heat to be *still fully scored*, owned-field writes never revert
a concurrent cooldown / timer, and a lost conditional write is never silent.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from beerpong_api.dal import heat, heat_flow, shuffle, votes
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
    _save_heat_state,  # pyright: ignore[reportPrivateUsage]
)
from beerpong_api.dal.matches import delete_match, list_matches
from beerpong_api.db.client import get_state_container
from beerpong_api.db.models import HeatMatchup, HeatState
from test_heat_flow import (
    ADMIN,
    Clock,
    _add_players,  # pyright: ignore[reportPrivateUsage]
    _finish_current_heat,  # pyright: ignore[reportPrivateUsage]
    _heat,  # pyright: ignore[reportPrivateUsage]
    _score,  # pyright: ignore[reportPrivateUsage]
    _score_all,  # pyright: ignore[reportPrivateUsage]
    _seated,  # pyright: ignore[reportPrivateUsage]
    _vote,  # pyright: ignore[reportPrivateUsage]
    _vote_documents,  # pyright: ignore[reportPrivateUsage]
    client,
)

RIVAL_TIMER = "2026-12-08T20:00:00+00:00"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(heat_flow, "utc_now", fake)
    return fake


def _rival_write_before_save(
    monkeypatch: pytest.MonkeyPatch, *, on_call: int, fields: dict[str, object]
) -> list[int]:
    """Make another request write ``fields`` just before the ``on_call``-th conditional save.

    The save that follows carries a stale etag, so it must lose with a 412 and retry
    against the rival's state rather than overwrite it. Returns the call counter.
    """
    real_save = heat._save_heat_state_if_unchanged  # pyright: ignore[reportPrivateUsage]
    calls: list[int] = []

    def save_with_rival(state: HeatState, etag: str | None) -> bool:
        calls.append(1)
        if len(calls) == on_call:
            _save_heat_state(_get_heat_state().model_copy(update=fields))
        return real_save(state, etag)

    monkeypatch.setattr(heat, "_save_heat_state_if_unchanged", save_with_rival)
    return calls


def _state_document_exists() -> None:
    """Persist the default state so later writes carry an etag (a missing doc has none)."""
    _save_heat_state(_get_heat_state())


# ── Auto-advance needs a heat that is still fully scored ─────────────


def test_admin_reset_during_cooldown_clears_cooldown_and_does_not_advance(clock: Clock) -> None:
    _finish_current_heat()
    assert _heat()["cooldown_ends_at"] is not None

    assert client.post("/admin/reset", headers=ADMIN).status_code == 200
    clock.advance(61)
    data = _heat()

    assert data["cooldown_ends_at"] is None
    assert data["current_heat"] == 1
    assert list_matches() == []


def test_poll_does_not_advance_a_cooldown_whose_scores_are_gone(clock: Clock) -> None:
    """The cooldown outlived its scores (a delete landed before ``on_score_removed`` ran)."""
    _finish_current_heat()
    for match in list_matches():
        delete_match(match.id)  # bypasses the route, so the cooldown is still set
    clock.advance(61)

    assert heat_flow.auto_advance_if_due() is False
    assert _get_heat_state().current_heat == 1


def test_score_deleted_between_the_poll_snapshot_and_the_guard_does_not_advance(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish_current_heat()
    clock.advance(61)
    real_due = heat_flow._is_cooldown_due  # pyright: ignore[reportPrivateUsage]
    deleted: list[bool] = []

    def due_then_delete(state: HeatState) -> bool:
        result = real_due(state)
        if result and not deleted:
            deleted.append(True)
            # The poller has decided to advance; an admin deletes a score before its guard runs.
            delete_match(list_matches()[0].id)
        return result

    monkeypatch.setattr(heat_flow, "_is_cooldown_due", due_then_delete)

    assert heat_flow.auto_advance_if_due() is False
    assert deleted == [True]
    assert _get_heat_state().current_heat == 1


# ── Owned-field writes never revert a concurrent write ───────────────


@pytest.mark.parametrize("rival_on_call", [1, 2], ids=["lineup-write", "forecast-write"])
def test_schedule_write_racing_a_timer_start_does_not_revert_it(
    monkeypatch: pytest.MonkeyPatch, rival_on_call: int
) -> None:
    _add_players(8)
    _state_document_exists()
    calls = _rival_write_before_save(
        monkeypatch, on_call=rival_on_call, fields={"heat_timer_started_at": RIVAL_TIMER}
    )

    _heat()  # the first read draws the lineup, then stores the forecast

    state = _get_heat_state()
    assert len(calls) >= 3  # the rival forced a retry of the write it raced
    assert state.heat_timer_started_at == RIVAL_TIMER
    assert state.stored_matchups
    assert state.forecast_key is not None


def test_admin_setting_racing_a_cooldown_does_not_revert_it(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish_current_heat()
    cooldown = (clock.now + timedelta(seconds=30)).isoformat()
    _rival_write_before_save(monkeypatch, on_call=1, fields={"cooldown_ends_at": cooldown})

    resp = client.post("/heat/timer-duration", json={"seconds": 120}, headers=ADMIN)

    assert resp.status_code == 200
    state = _get_heat_state()
    assert state.timer_duration == 120
    assert state.cooldown_ends_at == cooldown


# ── A lost conditional write is not silent ───────────────────────────


def test_start_timer_returns_503_when_the_conditional_write_keeps_losing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(4)
    _state_document_exists()
    monkeypatch.setattr(heat, "_save_heat_state_if_unchanged", lambda _state, _etag: False)

    resp = client.post("/heat/start-timer", headers=ADMIN)

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "1"
    assert "busy" in resp.json()["detail"]
    assert _get_heat_state().heat_timer_started_at is None


def test_admin_setting_returns_503_when_its_write_keeps_losing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(4)
    _state_document_exists()
    monkeypatch.setattr(heat, "_save_heat_state_if_unchanged", lambda _state, _etag: False)

    resp = client.post("/heat/tables", json={"count": 3}, headers=ADMIN)

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "1"
    monkeypatch.undo()
    assert _get_heat_state().tables != 3


def test_deciding_vote_returns_503_when_the_timer_write_keeps_losing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(4)
    a, b, *_ = _seated(_heat())
    assert client.post("/heat/vote-threshold", json={"pct": 50}, headers=ADMIN).status_code == 200
    _vote(a)
    monkeypatch.setattr(heat, "_save_heat_state_if_unchanged", lambda _state, _etag: False)

    resp = _vote(b)

    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "1"
    monkeypatch.undo()
    assert _get_heat_state().heat_timer_started_at is None
    # The vote itself is stored: the voter's retry re-decides it.
    assert {d["id"] for d in _vote_documents()} == {f"vote:1:{a}", f"vote:1:{b}"}
    assert _vote(b).json()["timer_started_at"] is not None


def test_poll_starts_the_cooldown_a_failed_score_hook_never_set(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_players(4)
    with monkeypatch.context() as patched:
        patched.setattr(heat_flow, "on_score_recorded", lambda: None)  # e.g. all retries lost
        _score_all(_heat())
    assert _get_heat_state().cooldown_ends_at is None

    healed = _heat()

    assert healed["current_heat"] == 1
    assert healed["cooldown_ends_at"] == (clock.now + timedelta(seconds=60)).isoformat()
    clock.advance(61)
    assert _heat()["current_heat"] == 2


def test_poll_clears_a_cooldown_that_outlived_its_scores(clock: Clock) -> None:
    _add_players(4)
    _score_all(_heat())
    assert _get_heat_state().cooldown_ends_at is not None
    for match in list_matches():
        delete_match(match.id)  # the route's on_score_removed never ran

    data = _heat()

    assert data["cooldown_ends_at"] is None
    assert _vote(_seated(data)[0]).status_code == 200  # voting is open again


def test_rewinding_onto_a_finished_heat_is_not_undone_by_a_poll(clock: Clock) -> None:
    _finish_current_heat()
    assert client.post("/heat/set", json={"heat": 1}, headers=ADMIN).status_code == 200

    first = _heat()
    clock.advance(61)
    second = _heat()

    assert first["cooldown_ends_at"] is None
    assert second["cooldown_ends_at"] is None
    assert second["current_heat"] == 1


def test_a_fresh_score_still_starts_the_cooldown_on_a_rewound_heat(clock: Clock) -> None:
    _finish_current_heat()
    assert client.post("/heat/set", json={"heat": 1}, headers=ADMIN).status_code == 200
    match_id = list_matches()[0].id
    assert client.delete(f"/matches/{match_id}", headers=ADMIN).status_code == 200

    _score_all(_heat())

    assert _heat()["cooldown_ends_at"] == (clock.now + timedelta(seconds=60)).isoformat()


def test_reshuffle_is_blocked_by_a_score_that_lands_before_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_players(4)
    heat_view = _heat()
    lineup = _get_heat_state().stored_matchups
    real_lineup = shuffle.generate_lineup
    scored: list[bool] = []

    def lineup_after_a_score(*args: Any, **kwargs: Any) -> Any:
        if not scored:
            scored.append(True)
            _score(heat_view["matchups"][0])  # lands between the check and the write
        return real_lineup(*args, **kwargs)

    monkeypatch.setattr(shuffle, "generate_lineup", lineup_after_a_score)

    resp = client.post("/heat/reshuffle", headers=ADMIN)

    assert resp.status_code == 409
    assert _get_heat_state().stored_matchups == lineup


# ── Votes after an advance ───────────────────────────────────────────


def test_auto_advance_keeps_votes_already_cast_for_the_new_heat(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish_current_heat()
    votes.put_vote(1, "ghost")  # a leftover of the finished heat
    clock.advance(61)
    real_clear = votes.clear_votes
    early_voter: list[str] = []

    def clear_after_an_early_vote(*, before_heat: int | None = None) -> None:
        # A player of heat 2 votes in the gap between the state write and this cleanup.
        pid = heat_flow.heat_player_ids(_get_heat_state())[0]
        early_voter.append(pid)
        votes.put_vote(2, pid)
        real_clear(before_heat=before_heat)

    monkeypatch.setattr(votes, "clear_votes", clear_after_an_early_vote)

    assert heat_flow.auto_advance_if_due() is True

    assert {d["id"] for d in _vote_documents()} == {f"vote:2:{early_voter[0]}"}
    assert _heat()["votes"] == early_voter


def test_clear_votes_before_heat_deletes_only_older_heats() -> None:
    votes.put_vote(1, "a")
    votes.put_vote(2, "b")
    votes.put_vote(3, "c")

    votes.clear_votes(before_heat=3)

    assert {d["id"] for d in _vote_documents()} == {"vote:3:c"}


def test_list_votes_filters_by_a_bound_heat_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    votes.put_vote(1, "a")
    votes.put_vote(2, "b")
    container = get_state_container()
    real_query: Callable[..., Any] = container.query_items  # pyright: ignore[reportAssignmentType]
    seen: list[list[dict[str, object]] | None] = []

    def spy_query(query: str, parameters: Any = None, **kwargs: Any) -> Any:
        seen.append(parameters)
        assert "@heat" in query
        return real_query(query=query, parameters=parameters, **kwargs)

    monkeypatch.setattr(container, "query_items", spy_query)

    assert votes.list_votes(2) == ["b"]
    assert seen == [[{"name": "@heat", "value": 2}]]


def test_fake_container_delete_of_a_missing_document_raises_the_cosmos_error() -> None:
    container = get_state_container()

    with pytest.raises(CosmosResourceNotFoundError):
        container.delete_item(item="nope", partition_key="default")


# ── Knockout-shaped (1v1) heats outside the regular phase ────────────


def test_voting_works_in_a_one_v_one_heat_outside_the_regular_phase(clock: Clock) -> None:
    ids = _add_players(4)
    matchup = HeatMatchup(
        team1_name="P00",
        team2_name="P01",
        table=1,
        team1_player_ids=[ids[0]],
        team2_player_ids=[ids[1]],
    )
    _save_heat_state(
        HeatState(mode="shuffled", phase="semifinals", current_heat=3, stored_matchups=[matchup])
    )

    first = _vote(ids[0])
    assert first.status_code == 200
    assert first.json()["votes_required"] == 2
    assert first.json()["votes"] == [ids[0]]
    assert first.json()["timer_started_at"] is None
    assert _vote(ids[2]).status_code == 400  # not seated in this heat
    decided = _vote(ids[1])

    assert decided.json()["timer_started_at"] == (clock.now + timedelta(seconds=6)).isoformat()
    assert {d["id"] for d in _vote_documents()} == {f"vote:3:{ids[0]}", f"vote:3:{ids[1]}"}


def test_a_one_v_one_heat_never_cools_down_or_auto_advances(clock: Clock) -> None:
    ids = _add_players(4)
    matchup = HeatMatchup(
        team1_name="P00",
        team2_name="P01",
        table=1,
        team1_player_ids=[ids[0]],
        team2_player_ids=[ids[1]],
    )
    _save_heat_state(
        HeatState(
            mode="shuffled",
            phase="semifinals",
            current_heat=3,
            stored_matchups=[matchup],
            cooldown_ends_at=(clock.now - timedelta(seconds=1)).isoformat(),
        )
    )

    assert heat_flow.auto_advance_if_due() is False
    assert _get_heat_state().current_heat == 3
