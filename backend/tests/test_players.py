"""Tests for player management endpoints."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from beerpong_api.dal.players import create_player
from beerpong_api.dal.teams import create_team
from beerpong_api.db.client import get_container
from beerpong_api.db.models import MatchResult, PlayerCreate, TeamCreate
from beerpong_api.main import app

client = TestClient(app)

ADMIN = {"X-Admin-Token": "changeme"}


def _register_team(name: str, member_names: list[str]) -> str:
    """Create the supplied players via the DAL then create the team. Returns team id."""
    ids: list[str] = []
    for member_name in member_names:
        player = create_player(PlayerCreate(name=member_name))
        ids.append(player.id)
    team = create_team(TeamCreate(name=name, member_ids=ids))
    return team.id


# ── Player listing ───────────────────────────────────────────────────


def test_list_players_empty() -> None:
    resp = client.get("/players")
    assert resp.status_code == 200
    assert resp.json() == []


# ── Player creation ──────────────────────────────────────────────────


def test_create_player_success() -> None:
    resp = client.post(
        "/players",
        json={"name": "Alice"},
        headers={"X-Admin-Token": "changeme"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "Alice"
    assert "id" in data
    assert "created_at" in data


def test_create_player_rejects_bad_token() -> None:
    resp = client.post(
        "/players",
        json={"name": "Alice"},
        headers={"X-Admin-Token": "wrong"},
    )
    assert resp.status_code == 403


def test_create_player_normalises_name() -> None:
    resp = client.post(
        "/players",
        json={"name": "  alice  "},
        headers={"X-Admin-Token": "changeme"},
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "Alice"


def test_create_player_rejects_empty_name() -> None:
    resp = client.post(
        "/players",
        json={"name": ""},
        headers={"X-Admin-Token": "changeme"},
    )
    assert resp.status_code == 422


# ── Player deletion ──────────────────────────────────────────────────


def test_delete_player_success() -> None:
    create_resp = client.post(
        "/players",
        json={"name": "Bob"},
        headers={"X-Admin-Token": "changeme"},
    )
    player_id = create_resp.json()["id"]

    resp = client.delete(
        f"/players/{player_id}",
        headers={"X-Admin-Token": "changeme"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "deleted"


def test_delete_player_not_found() -> None:
    resp = client.delete(
        f"/players/{uuid4()}",
        headers={"X-Admin-Token": "changeme"},
    )
    assert resp.status_code == 404


def test_delete_player_rejects_bad_token() -> None:
    resp = client.delete(
        f"/players/{uuid4()}",
        headers={"X-Admin-Token": "wrong"},
    )
    assert resp.status_code == 403


# ── DELETE /admin/players: wipe-all semantics ────────────────────────


@pytest.mark.usefixtures("fixed_mode")
def test_wipe_all_players_clears_team_rosters_and_keeps_matches() -> None:
    """Wiping players deletes every player, empties every team's member_ids, keeps matches."""
    # Arrange: 2 teams × 2 players, plus a match between them.
    _register_team("Foxes", ["F1", "F2"])
    _register_team("Wolves", ["W1", "W2"])
    client.post(
        "/matches",
        json={
            "team1_name": "Foxes",
            "team2_name": "Wolves",
            "team1_score": 6,
            "team2_score": 2,
        },
    )
    pre_players = client.get("/players").json()
    assert len(pre_players) == 4
    pre_matches = client.get("/matches").json()
    assert len(pre_matches) == 1

    # Act
    resp = client.delete("/admin/players", headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["deleted"] == 4

    assert client.get("/players").json() == []

    after_teams = client.get("/teams").json()
    assert len(after_teams) == 2
    assert all(t["member_ids"] == [] for t in after_teams)

    after_matches = client.get("/matches").json()
    assert len(after_matches) == 1


def test_wipe_all_players_empty_state() -> None:
    """Wiping players with no players present returns 200 and deleted==0."""
    # Arrange: nothing seeded.

    # Act
    resp = client.delete("/admin/players", headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    assert resp.json() == {"deleted": 0, "status": "ok"}


def test_wipe_all_players_rejects_bad_token() -> None:
    """Wrong admin token → 403 and no state change."""
    # Arrange
    _register_team("Keep", ["Ka", "Kb"])

    # Act
    resp = client.delete("/admin/players", headers={"X-Admin-Token": "wrong"})

    # Assert
    assert resp.status_code == 403
    players = client.get("/players").json()
    assert len(players) == 2


# ── Active flag ──────────────────────────────────────────────────────


def test_new_player_is_active_by_default() -> None:
    resp = client.post("/players", json={"name": "alice"}, headers=ADMIN)

    assert resp.status_code == 201
    assert resp.json()["active"] is True


def test_player_document_without_active_field_loads_as_active() -> None:
    from beerpong_api.db.client import get_players_container

    get_players_container().upsert_item(
        {
            "id": "legacy",
            "name": "Legacy",
            "team_id": None,
            "created_at": "2026-01-01T00:00:00+00:00",
            "tournamentId": "default",
        }
    )

    resp = client.get("/players")

    assert resp.json()[0]["active"] is True


def test_set_player_active_false_is_reflected_in_player_list() -> None:
    # Arrange
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]

    # Act
    resp = client.post(f"/players/{player_id}/active", json={"active": False}, headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    assert resp.json()["active"] is False
    listed = {p["id"]: p for p in client.get("/players").json()}
    assert listed[player_id]["active"] is False


def test_set_player_active_can_reactivate_player() -> None:
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]
    client.post(f"/players/{player_id}/active", json={"active": False}, headers=ADMIN)

    resp = client.post(f"/players/{player_id}/active", json={"active": True}, headers=ADMIN)

    assert resp.json()["active"] is True


def test_set_player_active_unknown_id_returns_404() -> None:
    resp = client.post(f"/players/{uuid4()}/active", json={"active": False}, headers=ADMIN)

    assert resp.status_code == 404


def test_set_player_active_without_valid_token_returns_403_and_changes_nothing() -> None:
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]

    wrong = client.post(
        f"/players/{player_id}/active", json={"active": False}, headers={"X-Admin-Token": "nope"}
    )
    missing = client.post(f"/players/{player_id}/active", json={"active": False})

    assert wrong.status_code == 403
    assert missing.status_code == 403
    assert client.get("/players").json()[0]["active"] is True


# ── Delete guard ─────────────────────────────────────────────────────


def _record_match(team1: str, team2: str, **extra: object) -> None:
    """Persist a match document directly (the guard is about stored references, not POST rules)."""
    match = MatchResult(
        team1_name=team1,
        team2_name=team2,
        team1_score=6,
        team2_score=2,
        **extra,  # pyright: ignore[reportArgumentType]  # test helper forwards arbitrary MatchResult fields
    )
    get_container().upsert_item(match.model_dump(by_alias=True))


def test_delete_player_referenced_by_player_ids_in_match_returns_409() -> None:
    # Arrange
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]
    _record_match("Alice & Bob", "Carol & Dave", team1_player_ids=[player_id, "other"])

    # Act
    resp = client.delete(f"/players/{player_id}", headers=ADMIN)

    # Assert
    assert resp.status_code == 409
    assert "disable" in resp.json()["detail"].lower()
    assert [p["id"] for p in client.get("/players").json()] == [player_id]


def test_delete_player_referenced_via_team2_player_ids_returns_409() -> None:
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]
    _record_match("X & Y", "Z & Alice", team2_player_ids=[player_id])

    resp = client.delete(f"/players/{player_id}", headers=ADMIN)

    assert resp.status_code == 409


def test_delete_player_on_team_with_recorded_match_returns_409() -> None:
    # Arrange - fixed mode: the match references the player's team by name
    team_id = _register_team("Alpha", ["Alice", "Bob"])
    _register_team("Beta", ["Carol", "Dave"])
    player_id = next(p["id"] for p in client.get("/players").json() if p["team_id"] == team_id)
    _record_match("Alpha", "Beta")

    # Act
    resp = client.delete(f"/players/{player_id}", headers=ADMIN)

    # Assert
    assert resp.status_code == 409
    assert any(
        t["id"] == team_id and player_id in t["member_ids"] for t in client.get("/teams").json()
    )


def test_delete_player_with_no_matches_still_succeeds_while_others_have_matches() -> None:
    # Arrange
    _register_team("Alpha", ["Alice", "Bob"])
    _register_team("Beta", ["Carol", "Dave"])
    loner_id = client.post("/players", json={"name": "Loner"}, headers=ADMIN).json()["id"]
    _record_match("Alpha", "Beta")

    # Act
    resp = client.delete(f"/players/{loner_id}", headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    assert loner_id not in [p["id"] for p in client.get("/players").json()]


def test_delete_disabled_player_with_matches_still_returns_409() -> None:
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]
    _record_match("Alice & Bob", "Carol & Dave", team1_player_ids=[player_id])
    client.post(f"/players/{player_id}/active", json={"active": False}, headers=ADMIN)

    resp = client.delete(f"/players/{player_id}", headers=ADMIN)

    assert resp.status_code == 409


def test_wipe_all_players_still_removes_players_referenced_by_matches() -> None:
    # Arrange - the explicit full wipe is not subject to the single-delete guard
    player_id = client.post("/players", json={"name": "Alice"}, headers=ADMIN).json()["id"]
    _record_match("Alice & Bob", "Carol & Dave", team1_player_ids=[player_id])

    # Act
    resp = client.delete("/admin/players", headers=ADMIN)

    # Assert
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 1
    assert client.get("/players").json() == []
