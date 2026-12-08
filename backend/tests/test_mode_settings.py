"""Tests for tournament mode, per-mode defaults and the new heat settings."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal.players import create_player
from beerpong_api.dal.teams import create_team
from beerpong_api.db.client import get_container, get_state_container
from beerpong_api.db.models import PlayerCreate, TeamCreate
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}
BAD_ADMIN = {"X-Admin-Token": "definitely-wrong"}

_COMMON_DEFAULTS = {
    "timer_duration": 600,
    "max_cups": 6,
    "appg_min_games": 3,
    "vote_threshold_pct": 50,
}
_SHUFFLED_DEFAULTS = {"mode": "shuffled", "tables": 1, **_COMMON_DEFAULTS}
_FIXED_DEFAULTS = {"mode": "fixed", "tables": 3, **_COMMON_DEFAULTS}


def _heat() -> dict[str, Any]:
    resp = client.get("/heat")
    assert resp.status_code == 200
    return resp.json()


def _post_mode(mode: str, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/admin/mode", json={"mode": mode}, headers=ADMIN if headers is None else headers
    )


def _register_team(name: str, members: list[str]) -> str:
    ids = [create_player(PlayerCreate(name=m)).id for m in members]
    return create_team(TeamCreate(name=name, member_ids=ids)).id


def _assert_settings(data: dict[str, Any], expected: dict[str, Any]) -> None:
    assert {key: data[key] for key in expected} == expected


# ── Defaults ─────────────────────────────────────────────────────────


def test_get_heat_empty_state_returns_shuffled_defaults() -> None:
    data = _heat()

    _assert_settings(data, _SHUFFLED_DEFAULTS)


def test_get_heat_empty_state_exposes_inert_later_story_fields() -> None:
    data = _heat()

    assert data["next_matchups"] == []
    assert data["next_sitting_out"] == []
    assert data["cooldown_ends_at"] is None
    assert data["votes"] == []
    assert data["votes_required"] == 0
    assert data["knockout_warning"] is None


def test_heat_state_document_without_new_fields_loads_with_defaults() -> None:
    # Arrange - a document persisted before mode / APPG / vote settings existed
    get_state_container().upsert_item(
        {
            "id": "heat_state",
            "tournamentId": "default",
            "current_heat": 4,
            "timer_duration": 480,
            "tables": 8,
            "max_cups": 6,
            "phase": "regular",
        }
    )

    # Act
    data = _heat()

    # Assert - old values survive, new fields take their defaults
    assert data["current_heat"] == 4
    assert data["tables"] == 8
    assert data["timer_duration"] == 480
    _assert_settings(data, {"mode": "shuffled", "appg_min_games": 3, "vote_threshold_pct": 50})


def test_match_document_without_new_fields_loads_with_defaults() -> None:
    # Arrange
    get_container().upsert_item(
        {
            "id": "old-match",
            "tournamentId": "default",
            "created_at": "2026-01-01T00:00:00+00:00",
            "team1_name": "Alpha",
            "team2_name": "Beta",
            "team1_score": 6,
            "team2_score": 3,
            "heat": 1,
            "phase": "regular",
        }
    )

    # Act
    resp = client.get("/matches")

    # Assert
    assert resp.status_code == 200
    match = resp.json()[0]
    assert match["table"] is None
    assert match["team1_player_ids"] == []
    assert match["team2_player_ids"] == []


def test_create_match_persists_table_and_player_ids() -> None:
    # Act
    resp = client.post(
        "/matches",
        json={
            "team1_name": "Alice & Bob",
            "team2_name": "Carol & Dave",
            "team1_score": 6,
            "team2_score": 2,
            "table": 2,
            "team1_player_ids": ["p1", "p2"],
            "team2_player_ids": ["p3", "p4"],
        },
    )

    # Assert
    assert resp.status_code == 201
    data = resp.json()
    assert data["table"] == 2
    assert data["team1_player_ids"] == ["p1", "p2"]
    assert data["team2_player_ids"] == ["p3", "p4"]


# ── POST /admin/mode ─────────────────────────────────────────────────


def test_switch_mode_to_fixed_wipes_progress_and_applies_fixed_defaults() -> None:
    # Arrange - registered roster, a recorded match, advanced heat, tweaked settings
    _register_team("Alpha", ["Alice", "Bob"])
    _register_team("Beta", ["Carol", "Dave"])
    assert (
        client.post(
            "/matches",
            json={"team1_name": "Alpha", "team2_name": "Beta", "team1_score": 6, "team2_score": 1},
        ).status_code
        == 201
    )
    client.post("/heat/start-next", headers=ADMIN)
    client.post("/heat/timer-duration", json={"seconds": 900}, headers=ADMIN)
    client.post("/heat/max-cups", json={"count": 10}, headers=ADMIN)
    client.post("/heat/start-timer", headers=ADMIN)
    client.post("/heat/frozen", json={"frozen": True}, headers=ADMIN)

    # Act
    resp = _post_mode("fixed")

    # Assert
    assert resp.status_code == 200
    data = resp.json()
    _assert_settings(data, _FIXED_DEFAULTS)
    assert data["current_heat"] == 1
    assert data["timer_started_at"] is None
    assert data["frozen"] is False
    assert data["phase"] == "regular"
    assert client.get("/matches").json() == []
    assert len(client.get("/players").json()) == 4
    assert {t["name"] for t in client.get("/teams").json()} == {"Alpha", "Beta"}
    _assert_settings(_heat(), _FIXED_DEFAULTS)


def test_switch_mode_back_to_shuffled_resets_all_settings_to_shuffled_defaults() -> None:
    # Arrange
    _post_mode("fixed")
    client.post("/heat/tables", json={"count": 5}, headers=ADMIN)
    client.post("/heat/timer-duration", json={"seconds": 1200}, headers=ADMIN)
    client.post("/heat/appg-min-games", json={"count": 7}, headers=ADMIN)
    client.post("/heat/vote-threshold", json={"pct": 80}, headers=ADMIN)

    # Act
    resp = _post_mode("shuffled")

    # Assert
    assert resp.status_code == 200
    _assert_settings(resp.json(), _SHUFFLED_DEFAULTS)
    _assert_settings(_heat(), _SHUFFLED_DEFAULTS)


@pytest.mark.parametrize("headers", [BAD_ADMIN, {}], ids=["wrong-token", "missing-token"])
def test_switch_mode_without_valid_token_returns_403_and_changes_nothing(
    headers: dict[str, str],
) -> None:
    # Arrange
    client.post(
        "/matches", json={"team1_name": "A", "team2_name": "B", "team1_score": 6, "team2_score": 0}
    )
    client.post("/heat/tables", json={"count": 4}, headers=ADMIN)

    # Act
    resp = _post_mode("fixed", headers)

    # Assert
    assert resp.status_code == 403
    assert _heat()["mode"] == "shuffled"
    assert _heat()["tables"] == 4
    assert len(client.get("/matches").json()) == 1


@pytest.mark.parametrize("payload", [{"mode": "banana"}, {"mode": ""}, {"mode": "FIXED"}, {}])
def test_switch_mode_with_unknown_mode_returns_400_and_changes_nothing(
    payload: dict[str, str],
) -> None:
    # Arrange
    client.post(
        "/matches", json={"team1_name": "A", "team2_name": "B", "team1_score": 6, "team2_score": 0}
    )

    # Act
    resp = client.post("/admin/mode", json=payload, headers=ADMIN)

    # Assert
    assert resp.status_code == 400
    assert len(client.get("/matches").json()) == 1


# ── Settings endpoints ───────────────────────────────────────────────


def test_set_appg_min_games_persists_and_is_returned_in_heat_info() -> None:
    resp = client.post("/heat/appg-min-games", json={"count": 5}, headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json()["appg_min_games"] == 5
    assert _heat()["appg_min_games"] == 5


@pytest.mark.parametrize("count", [0, -1])
def test_set_appg_min_games_below_one_returns_400(count: int) -> None:
    resp = client.post("/heat/appg-min-games", json={"count": count}, headers=ADMIN)

    assert resp.status_code == 400
    assert _heat()["appg_min_games"] == 3


def test_set_appg_min_games_missing_count_returns_400() -> None:
    resp = client.post("/heat/appg-min-games", json={}, headers=ADMIN)

    assert resp.status_code == 400


@pytest.mark.parametrize("pct", [1, 50, 100])
def test_set_vote_threshold_in_range_persists(pct: int) -> None:
    resp = client.post("/heat/vote-threshold", json={"pct": pct}, headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json()["vote_threshold_pct"] == pct
    assert _heat()["vote_threshold_pct"] == pct


@pytest.mark.parametrize("pct", [0, 101, -5])
def test_set_vote_threshold_out_of_range_returns_400(pct: int) -> None:
    resp = client.post("/heat/vote-threshold", json={"pct": pct}, headers=ADMIN)

    assert resp.status_code == 400
    assert _heat()["vote_threshold_pct"] == 50


@pytest.mark.parametrize(
    ("path", "body"),
    [("/heat/appg-min-games", {"count": 4}), ("/heat/vote-threshold", {"pct": 70})],
)
@pytest.mark.parametrize("headers", [BAD_ADMIN, {}], ids=["wrong-token", "missing-token"])
def test_new_settings_endpoints_without_valid_token_return_403(
    path: str, body: dict[str, int], headers: dict[str, str]
) -> None:
    resp = client.post(path, json=body, headers=headers)

    assert resp.status_code == 403
    _assert_settings(_heat(), {"appg_min_games": 3, "vote_threshold_pct": 50})


# ── Auth is checked before body validation ───────────────────────────

_MALFORMED_BODIES = [
    ("/admin/mode", {"mode": 5}),
    ("/heat/appg-min-games", {"count": "x"}),
    ("/heat/vote-threshold", {"pct": [1]}),
    ("/players/some-id/active", {"active": "not-a-bool"}),
    ("/players/some-id/active", {}),
]


@pytest.mark.parametrize(("path", "body"), _MALFORMED_BODIES)
@pytest.mark.parametrize("headers", [BAD_ADMIN, {}], ids=["wrong-token", "missing-token"])
def test_new_admin_endpoints_with_bad_token_and_malformed_body_return_403(
    path: str, body: dict[str, Any], headers: dict[str, str]
) -> None:
    resp = client.post(path, json=body, headers=headers)

    assert resp.status_code == 403
    _assert_settings(_heat(), _SHUFFLED_DEFAULTS)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/admin/mode", {"mode": 5}),
        ("/heat/appg-min-games", {"count": "x"}),
        ("/heat/vote-threshold", {"pct": [1]}),
    ],
)
def test_new_admin_endpoints_with_valid_token_and_wrong_typed_value_return_422(
    path: str, body: dict[str, Any]
) -> None:
    resp = client.post(path, json=body, headers=ADMIN)

    assert resp.status_code == 422
    _assert_settings(_heat(), _SHUFFLED_DEFAULTS)


# ── Reset preserves mode and settings ────────────────────────────────


@pytest.mark.parametrize("path", ["/admin/reset", "/admin/reset-tournament"])
def test_admin_reset_preserves_mode_and_settings(path: str) -> None:
    # Arrange - fixed mode with every setting moved off its default
    _post_mode("fixed")
    client.post("/heat/tables", json={"count": 4}, headers=ADMIN)
    client.post("/heat/max-cups", json={"count": 10}, headers=ADMIN)
    client.post("/heat/appg-min-games", json={"count": 7}, headers=ADMIN)
    client.post("/heat/vote-threshold", json={"pct": 80}, headers=ADMIN)
    client.post("/heat/timer-duration", json={"seconds": 300}, headers=ADMIN)
    expected = {
        "mode": "fixed",
        "tables": 4,
        "max_cups": 10,
        "appg_min_games": 7,
        "vote_threshold_pct": 80,
        "timer_duration": 300,
    }
    _assert_settings(_heat(), expected)

    # Act
    resp = client.post(path, headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    _assert_settings(_heat(), expected)


# ── POST /heat/tables mode awareness ─────────────────────────────────


def _register_nine_teams() -> None:
    for i in range(1, 10):
        _register_team(f"Team{i:02d}", [f"P{i}A", f"P{i}B"])


def test_set_tables_in_shuffled_mode_skips_team_count_rule() -> None:
    # Arrange - 9 fixed teams would reject 2 tables in fixed mode (2 * 4 < 9)
    _register_nine_teams()

    # Act
    resp = client.post("/heat/tables", json={"count": 1}, headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    assert resp.json()["tables"] == 1


def test_set_tables_in_shuffled_mode_still_rejects_zero() -> None:
    resp = client.post("/heat/tables", json={"count": 0}, headers=ADMIN)

    assert resp.status_code == 400


def test_set_tables_in_fixed_mode_keeps_team_count_rule() -> None:
    # Arrange
    _register_nine_teams()
    _post_mode("fixed")

    # Act
    too_few = client.post("/heat/tables", json={"count": 2}, headers=ADMIN)
    enough = client.post("/heat/tables", json={"count": 3}, headers=ADMIN)

    # Assert
    assert too_few.status_code == 400
    assert enough.status_code == 200
