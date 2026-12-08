"""Shuffled 1v1 knockout edge cases: heat collisions, lost writes, admin deletes, contract fields."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from beerpong_api.dal import heat as heat_mod
from beerpong_api.dal import knockout, votes
from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage]
)
from beerpong_api.dal.heat_flow import is_heat_finished
from beerpong_api.dal.matches import delete_match, list_matches
from beerpong_api.db.client import get_container
from beerpong_api.db.models import HeatState, MatchResult
from test_shuffled_knockout import (
    ADMIN,
    _advance,
    _heat,
    _insert_regular,
    _names,
    _ranked_players,
    _score,
    _score_ok,
    _seeded_rng,  # noqa: F401  (autouse fixture of the helper module)
    _start,
    _vote,
    client,
)

CHANGED_MESSAGE = knockout.CHANGED_MESSAGE


def _finals_match(final: dict[str, Any], s1: int, s2: int) -> MatchResult:
    return MatchResult(
        team1_name=final["team1_name"],
        team2_name=final["team2_name"],
        team1_score=s1,
        team2_score=s2,
        heat=_get_heat_state().current_heat,
        phase="finals",
        table=1,
        team1_player_ids=final["team1_player_ids"],
        team2_player_ids=final["team2_player_ids"],
    )


def _play_to_the_final(tables: int) -> dict[str, Any]:
    """Start the bracket, score both semi-finals (Ann beats Dee, Ben beats Cal), return the Final."""
    _ranked_players(tables=tables)
    matchups = _start()["matchups"]
    _score_ok(matchups[0])
    if tables >= 2:
        _score_ok(matchups[1])
    else:
        assert _advance().status_code == 200
        _score_ok(_heat()["matchups"][0])
    return _advance().json()["matchups"][0]


# ── Heat collision with stale regular-phase matches ──────────────────


@pytest.mark.parametrize(("tables", "stale_heat"), [(2, 2), (1, 2), (1, 7)])
def test_knockout_started_after_the_heat_was_set_back_never_collides_with_stale_matches(
    tables: int, stale_heat: int
) -> None:
    ids = _ranked_players(tables=tables)
    _insert_regular([ids["Ann"], ids["Ben"]], [ids["Cal"], ids["Dee"]], 6, 2, heat=stale_heat)
    assert _heat()["current_heat"] == 1  # regular play reached a later heat, then was rewound

    started = _start()

    assert started["current_heat"] == stale_heat + 1
    first = started["matchups"][0]
    assert first["recorded"] is False, "the stale match is not shown as a bracket result"
    assert not is_heat_finished(_get_heat_state(), list_matches())
    assert _advance().status_code == 400  # nothing recorded yet
    _score_ok(first)  # not "Match has already been submitted"


@pytest.mark.parametrize("tables", [1, 2])
def test_bracket_with_a_stale_future_match_runs_through_to_the_champion(tables: int) -> None:
    ids = _ranked_players(tables=tables)
    _insert_regular([ids["Eli"], ids["Fay"]], [ids["Ben"], ids["Dee"]], 6, 2, heat=3)
    matchups = _start()["matchups"]
    _score_ok(matchups[0])
    if tables >= 2:
        _score_ok(matchups[1])
    else:
        assert _advance().status_code == 200
        _score_ok(_heat()["matchups"][0])

    final = _advance()
    assert final.status_code == 200
    _score_ok(final.json()["matchups"][0], 6, 1)

    info = _heat()
    assert (info["phase"], info["frozen"]) == ("complete", True)
    assert info["champion"] is not None


def test_stale_match_at_the_final_heat_number_cannot_complete_the_tournament_early() -> None:
    ids = _ranked_players(tables=2)
    for stale_heat in (2, 3):
        _insert_regular([ids["Ann"], ids["Eli"]], [ids["Cal"], ids["Fay"]], 6, 2, heat=stale_heat)
    matchups = _start()["matchups"]
    _score_ok(matchups[0])
    _score_ok(matchups[1])

    final = _advance().json()

    assert final["phase"] == "finals"
    assert _heat()["phase"] == "finals"  # a poll does not complete a Final nobody played


# ── Start / advance re-check at write time ───────────────────────────


def test_start_is_rejected_when_a_score_changes_the_seeds_before_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = _ranked_players(tables=2)
    real_gate = knockout.evaluate_gate
    calls: list[int] = []

    def gate_then_score(*args: Any, **kwargs: Any) -> knockout.KnockoutGate:
        gate = real_gate(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:  # a score lands between the gate read and the write
            _insert_regular([ids["Eli"], ids["Fay"]], [ids["Dee"], ids["Cal"]], 6, 0)
        return gate

    monkeypatch.setattr(knockout, "evaluate_gate", gate_then_score)

    resp = client.post("/admin/start-knockout", headers=ADMIN)

    assert resp.status_code == 400
    assert resp.json()["detail"] == CHANGED_MESSAGE
    assert _get_heat_state().phase == "regular"
    assert _get_heat_state().knockout_seed_player_ids == []


def test_advance_is_rejected_when_a_semifinal_is_deleted_before_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1)
    _score_ok(sf2)
    real_list = knockout.list_matches
    calls: list[int] = []

    def list_then_delete(*args: Any, **kwargs: Any) -> list[MatchResult]:
        result = real_list(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:  # an admin deletes a semi-final after advance read the results
            delete_match(next(m.id for m in result if m.phase == "semifinals"))
        return result

    monkeypatch.setattr(knockout, "list_matches", list_then_delete)

    resp = _advance()

    assert resp.status_code == 400
    assert resp.json()["detail"] == CHANGED_MESSAGE
    assert _get_heat_state().phase == "semifinals"


def test_advance_is_rejected_as_already_moved_on_when_another_admin_advanced_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    _score_ok(sf1)
    real_list = knockout.list_matches
    calls: list[int] = []

    def list_then_advance(*args: Any, **kwargs: Any) -> list[MatchResult]:
        result = real_list(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:  # a second admin advances the bracket after this one read the results
            assert _advance().status_code == 200
        return result

    monkeypatch.setattr(knockout, "list_matches", list_then_advance)
    heat_before = _get_heat_state().current_heat

    resp = _advance()

    assert resp.status_code == 400
    assert resp.json()["detail"] == knockout.ALREADY_MOVED_ON_MESSAGE
    assert _get_heat_state().current_heat == heat_before + 1


def test_state_changed_messages_keep_the_wording_the_frontend_matches_on() -> None:
    assert knockout.CHANGED_MESSAGE == (
        "The standings or results changed while this was being applied. Reload and retry."
    )
    assert knockout.ALREADY_MOVED_ON_MESSAGE == "The bracket has already moved on. Reload the page."


def test_frontend_state_changed_pattern_matches_both_backend_messages() -> None:
    source = (Path(__file__).parents[2] / "frontend" / "heatflow.js").read_text(encoding="utf-8")
    found = re.search(r"STATE_CHANGED_PATTERN\s*=\s*/(?P<body>.+)/(?P<flags>[a-z]*);", source)
    assert found is not None, "STATE_CHANGED_PATTERN not found in frontend/heatflow.js"
    assert found["flags"] == "i"
    pattern = re.compile(found["body"], re.IGNORECASE)

    assert pattern.search(knockout.CHANGED_MESSAGE)
    assert pattern.search(knockout.ALREADY_MOVED_ON_MESSAGE)
    assert not pattern.search(knockout.ALREADY_STARTED_MESSAGE)


def test_knockout_heat_does_not_list_unseated_active_players_as_sitting_out() -> None:
    ids = _ranked_players(tables=2)  # Eli and Fay are active but have no knockout seat

    data = _start()

    seated = {
        pid for mu in data["matchups"] for pid in mu["team1_player_ids"] + mu["team2_player_ids"]
    }
    assert {ids["Eli"], ids["Fay"]}.isdisjoint(seated)
    assert data["teams_sitting_out"] == []
    assert data["sitting_out_player_ids"] == []
    assert _heat()["sitting_out_player_ids"] == []


# ── Votes at bracket transitions ─────────────────────────────────────


def test_start_keeps_a_vote_already_cast_for_the_first_bracket_heat() -> None:
    ids = _ranked_players(tables=2)
    votes.put_vote(1, ids["Fay"])  # an old regular-heat vote
    votes.put_vote(2, ids["Ann"])  # arrived in the write-to-clear gap

    _start()

    assert votes.list_votes(1) == []
    assert votes.list_votes(2) == [ids["Ann"]]


def test_advance_keeps_a_vote_already_cast_for_the_next_bracket_heat() -> None:
    ids = _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    _score_ok(sf1)
    _score_ok(sf2)
    votes.put_vote(2, ids["Fay"])
    votes.put_vote(3, ids["Ann"])

    assert _advance().status_code == 200

    assert votes.list_votes(2) == []
    assert votes.list_votes(3) == [ids["Ann"]]


# ── The Final's completing write is lost ─────────────────────────────


def _lose_the_completing_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every conditional heat-state write that would move the phase to complete loses its race."""
    original = heat_mod._save_heat_state_if_unchanged  # pyright: ignore[reportPrivateUsage]

    def lossy(state: HeatState, etag: str | None) -> bool:
        return False if state.phase == "complete" else original(state, etag)

    monkeypatch.setattr(heat_mod, "_save_heat_state_if_unchanged", lossy)


def test_recording_the_final_succeeds_when_the_completing_write_keeps_losing_the_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final = _play_to_the_final(tables=2)
    _lose_the_completing_write(monkeypatch)

    resp = _score(final, 6, 1)

    assert resp.status_code == 201, "the score is stored, so the client must not be told to retry"
    assert resp.json()["team1_score"] == 6
    assert _get_heat_state().phase == "finals"  # not completed yet
    # The retry the old 503 invited is refused: the Final really is stored (once).
    assert _score(final, 1, 6).status_code == 400
    assert len([m for m in list_matches() if m.phase == "finals"]) == 1
    # While completion is pending: no way to advance past the Final, and polls stay healthy.
    assert _advance().status_code == 400
    assert _heat()["champion"] is None


def test_the_next_poll_completes_a_final_whose_completing_write_was_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final = _play_to_the_final(tables=2)
    with monkeypatch.context() as patch:
        _lose_the_completing_write(patch)
        assert _score(final, 6, 1).status_code == 201
        assert _heat()["phase"] == "finals"  # the poll loses the race too, and still answers

    healed = _heat()

    assert (healed["phase"], healed["frozen"]) == ("complete", True)
    assert healed["champion"] == final["team1_name"]
    assert healed["champion_player_id"] == final["team1_player_ids"][0]


# ── Voting after the tournament ──────────────────────────────────────


def test_vote_in_the_complete_phase_is_rejected_and_never_starts_a_timer() -> None:
    final = _play_to_the_final(tables=2)
    _score_ok(final, 6, 1)
    assert _heat()["phase"] == "complete"

    first = _vote(final["team1_player_ids"][0])
    second = _vote(final["team2_player_ids"][0])

    assert (first.status_code, second.status_code) == (400, 400)
    assert "complete" in first.json()["detail"]
    assert _heat()["timer_started_at"] is None
    assert votes.list_votes(_get_heat_state().current_heat) == []


# ── Ties and deletes in a bracket ────────────────────────────────────


@pytest.mark.parametrize("frozen", [True, False])
def test_tied_score_in_the_complete_phase_is_rejected_and_stores_nothing(frozen: bool) -> None:
    final = _play_to_the_final(tables=2)
    _score_ok(final, 6, 1)
    if not frozen:
        client.post("/heat/frozen", json={"frozen": False}, headers=ADMIN)
    stored = len(list_matches())

    resp = _score(final, 3, 3)

    assert resp.status_code == 400
    assert len(list_matches()) == stored
    assert _heat()["champion"] == final["team1_name"]


def test_deleting_the_final_leaves_a_frozen_complete_tournament_without_a_champion() -> None:
    final = _play_to_the_final(tables=2)
    _score_ok(final, 6, 1)
    stored = next(m for m in list_matches() if m.phase == "finals")

    assert client.delete(f"/matches/{stored.id}", headers=ADMIN).status_code == 200

    info = _heat()
    assert (info["phase"], info["frozen"], info["champion"]) == ("complete", True, None)
    # Documented limitation (as fixed mode): roll back with set heat, then replay.
    rolled = client.post("/heat/set", json={"heat": 1}, headers=ADMIN).json()
    assert (rolled["phase"], rolled["frozen"]) == ("regular", False)


def test_deleting_the_first_semifinal_after_advancing_blocks_the_final_until_a_rollback() -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    _score_ok(sf1)
    sf1_match = next(m for m in list_matches() if m.phase == "semifinals")
    assert _advance().status_code == 200
    _score_ok(_heat()["matchups"][0])
    assert client.delete(f"/matches/{sf1_match.id}", headers=ADMIN).status_code == 200

    blocked = _advance()

    assert blocked.status_code == 400
    assert "Semi-final" in blocked.json()["detail"]
    rolled = client.post("/heat/set", json={"heat": 1}, headers=ADMIN).json()
    assert (rolled["phase"], rolled["knockout_allowed"]) == ("regular", True)
    assert _start()["phase"] == "semifinals"  # the bracket can be replayed


# ── One standing match per slot ──────────────────────────────────────


def test_duplicate_semifinal_documents_resolve_to_the_first_submitted_everywhere() -> None:
    ids = _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]
    heat = _get_heat_state().current_heat
    now = datetime.now(UTC)
    for created_at, s1, s2 in (
        ((now - timedelta(minutes=5)).isoformat(), 6, 1),  # first: side 1 (seed 1) wins
        (now.isoformat(), 1, 6),  # a racing duplicate that says the opposite
    ):
        doc = MatchResult(
            team1_name=sf1["team1_name"],
            team2_name=sf1["team2_name"],
            team1_score=s1,
            team2_score=s2,
            heat=heat,
            phase="semifinals",
            table=sf1["table"],
            team1_player_ids=sf1["team1_player_ids"],
            team2_player_ids=sf1["team2_player_ids"],
            created_at=created_at,
        )
        get_container().upsert_item(doc.model_dump(by_alias=True))  # pyright: ignore[reportUnknownMemberType]
    _score_ok(sf2)

    viewed = _heat()["matchups"][0]
    final = _advance().json()["matchups"][0]

    assert (viewed["team1_score"], viewed["team2_score"]) == (6, 1)
    assert final["team1_player_ids"] == [ids["Ann"]]  # seed 1 won SF1 on the first document


# ── API contract: knockout_round / next_knockout_round ───────────────


def _rounds() -> tuple[str | None, str | None]:
    info = _heat()
    return info["knockout_round"], info["next_knockout_round"]


def test_rounds_are_null_in_the_regular_phase() -> None:
    _ranked_players(tables=1)

    assert _rounds() == (None, None)


def test_rounds_follow_a_one_table_bracket_from_sf1_to_the_champion() -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    assert _rounds() == ("sf1", "sf2")
    assert [_names(m) for m in _heat()["next_matchups"]] != []  # SF2 waits in next_matchups
    _score_ok(sf1)
    _advance()
    assert _rounds() == ("sf2", None)
    assert _heat()["next_matchups"] == []
    _score_ok(_heat()["matchups"][0])
    final = _advance().json()["matchups"][0]
    assert _rounds() == ("final", None)
    _score_ok(final, 6, 1)
    assert _rounds() == ("final", None)  # the finished tournament still reports its Final


def test_rounds_report_both_semifinals_as_one_shared_heat_with_two_tables() -> None:
    _ranked_players(tables=2)
    sf1, sf2 = _start()["matchups"]

    assert _rounds() == ("sf", None)
    _score_ok(sf1)
    _score_ok(sf2)
    _advance()
    assert _rounds() == ("final", None)


def test_rounds_are_null_in_fixed_mode(fixed_mode: None) -> None:
    info = _heat()

    assert (info["knockout_round"], info["next_knockout_round"]) == (None, None)


# ── No empty forecast written per bracket transition ─────────────────


def test_bracket_transitions_do_not_persist_a_forecast() -> None:
    _ranked_players(tables=1)
    _start()
    _heat()
    assert _get_heat_state().forecast_key is None
    _score_ok(_heat()["matchups"][0])
    _advance()
    _heat()

    assert _get_heat_state().forecast_key is None


# ── Mode switch in the middle of a knockout ──────────────────────────


@pytest.mark.parametrize("target", ["fixed", "shuffled"])
def test_switching_mode_mid_knockout_clears_every_bracket_field(target: str) -> None:
    _ranked_players(tables=1)
    sf1 = _start()["matchups"][0]
    _score_ok(sf1)

    resp = client.post("/admin/mode", json={"mode": target}, headers=ADMIN)

    assert resp.status_code == 200
    state = _get_heat_state()
    assert (state.phase, state.frozen, state.current_heat) == ("regular", False, 1)
    assert state.knockout_seeds == []
    assert state.knockout_seed_player_ids == []
    assert state.knockout_pending == []
    info = resp.json()
    assert (info["knockout_round"], info["next_knockout_round"], info["champion"]) == (
        None,
        None,
        None,
    )
    assert list_matches() == []
