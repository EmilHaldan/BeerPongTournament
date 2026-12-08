"""Every admin route answers a missing or wrong ``X-Admin-Token`` with 403.

The routes are enumerated from the router (anything depending on ``require_admin``), so a
new admin route is covered automatically. The router is also deny-by-default: every route
must be listed either in ``_PUBLIC_ROUTES`` or as an admin route, so a new route that
forgets the dependency fails ``test_every_route_is_deliberately_public_or_admin`` until it
is classified on purpose, and a public route that becomes admin-only fails the same test.
"""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from beerpong_api.api.routes import require_admin
from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)
ADMIN = {"X-Admin-Token": get_settings().ADMIN_TOKEN}

_IGNORED_METHODS = {"HEAD", "OPTIONS"}

# Routes the ticket names explicitly; guards against the enumeration silently going empty.
_EXPECTED_ADMIN_ROUTES = {
    ("POST", "/teams"),
    ("DELETE", "/teams/{team_id}"),
    ("POST", "/players"),
    ("DELETE", "/players/{player_id}"),
    ("POST", "/players/{player_id}/team"),
    ("DELETE", "/matches/{match_id}"),
    ("POST", "/admin/reset"),
    ("POST", "/admin/verify"),
    ("DELETE", "/admin/teams"),
    ("DELETE", "/admin/players"),
    ("POST", "/admin/start-knockout"),
    ("POST", "/admin/reset-tournament"),
    ("POST", "/admin/teams/upload-csv"),
    ("POST", "/heat/start-next"),
    ("POST", "/heat/set"),
    ("POST", "/heat/start-timer"),
    ("POST", "/heat/timer-duration"),
    ("POST", "/heat/tables"),
    ("POST", "/heat/max-cups"),
    ("POST", "/heat/frozen"),
    ("POST", "/admin/mode"),
    ("POST", "/heat/reshuffle"),
    ("POST", "/heat/appg-min-games"),
    ("POST", "/heat/vote-threshold"),
    ("POST", "/players/{player_id}/active"),
}

# Routes that are deliberately open to everyone. Adding a route to the app without
# classifying it here (public) or giving it ``require_admin`` fails the guard test.
_PUBLIC_ROUTES = {
    ("GET", "/health"),
    ("GET", "/heat"),
    ("POST", "/heat/vote"),
    ("GET", "/matches"),
    ("POST", "/matches"),
    ("GET", "/players"),
    ("GET", "/teams"),
    ("GET", "/teams/names"),
    ("GET", "/leaderboard"),
    ("GET", "/leaderboard/players"),
}


def _api_routes() -> list[APIRoute]:
    return [route for route in app.routes if isinstance(route, APIRoute)]


def _uses_require_admin(route: APIRoute) -> bool:
    return any(dep.call is require_admin for dep in route.dependant.dependencies)


def _admin_routes() -> list[tuple[str, str]]:
    return sorted(
        (method, route.path)
        for route in _api_routes()
        if _uses_require_admin(route)
        for method in route.methods - _IGNORED_METHODS
    )


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "some-id", path)


def test_admin_route_enumeration_covers_every_expected_route() -> None:
    enumerated = set(_admin_routes())

    assert enumerated >= _EXPECTED_ADMIN_ROUTES


def test_every_route_is_deliberately_public_or_admin() -> None:
    all_routes = {
        (method, route.path)
        for route in _api_routes()
        for method in route.methods - _IGNORED_METHODS
    }

    assert all_routes == _PUBLIC_ROUTES | set(_admin_routes())


def test_public_routes_do_not_depend_on_require_admin() -> None:
    gated_public = [
        (method, route.path)
        for route in _api_routes()
        if _uses_require_admin(route)
        for method in route.methods - _IGNORED_METHODS
        if (method, route.path) in _PUBLIC_ROUTES
    ]

    assert gated_public == []


def test_no_route_checks_the_admin_header_outside_require_admin() -> None:
    offenders = [
        route.path
        for route in _api_routes()
        if any(param.alias == "X-Admin-Token" for param in route.dependant.header_params)
    ]

    assert offenders == []


@pytest.mark.parametrize(("method", "path"), _admin_routes())
def test_admin_route_missing_token_returns_403(method: str, path: str) -> None:
    resp = client.request(method, _concrete(path))

    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid admin token"}


@pytest.mark.parametrize(("method", "path"), _admin_routes())
def test_admin_route_wrong_token_returns_403(method: str, path: str) -> None:
    resp = client.request(method, _concrete(path), headers={"X-Admin-Token": "definitely-wrong"})

    assert resp.status_code == 403
    assert resp.json() == {"detail": "Invalid admin token"}


@pytest.mark.parametrize(("method", "path"), _admin_routes())
def test_admin_route_bad_token_wins_over_body_validation(method: str, path: str) -> None:
    # Valid JSON of the wrong shape: schema validation would answer 422 if it ran first.
    resp = client.request(method, _concrete(path), json=["not", "an", "object"])

    assert resp.status_code == 403


def test_admin_verify_correct_token_returns_ok() -> None:
    resp = client.post("/admin/verify", headers=ADMIN)

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
