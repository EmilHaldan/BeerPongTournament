"""The heat-state leaf module: public accessors and the no-cycles guarantee."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from beerpong_api.dal import heat, heat_state
from beerpong_api.dal.heat_state import (
    HeatStateConflictError,
    get_state,
    save_state,
    save_state_if_unchanged,
    update_state_if,
)
from beerpong_api.db.models import DEFAULT_APPG_MIN_GAMES, HeatState


def test_get_appg_min_games_fresh_state_returns_default() -> None:
    assert heat_state.get_appg_min_games() == DEFAULT_APPG_MIN_GAMES


def test_get_appg_min_games_after_admin_change_returns_new_value() -> None:
    heat.set_appg_min_games(7)

    assert heat_state.get_appg_min_games() == 7


def test_heat_state_module_imports_no_other_dal_module() -> None:
    tree = ast.parse(Path(heat_state.__file__).read_text(encoding="utf-8"))

    imported = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert not [name for name in imported if name.startswith("beerpong_api.dal")]


# ── Guarded writes ───────────────────────────────────────────────────


def _versioned() -> tuple[HeatState, str | None]:
    return heat_state._get_state_versioned()  # pyright: ignore[reportPrivateUsage]


def _always_lose_the_race(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make a rival write land before every conditional save, so each one gets a 412.

    The rival bumps ``current_heat`` so every attempt also sees a changed document.
    Returns a list with one entry per conditional save attempted.
    """
    real_save = heat_state.save_state_if_unchanged
    attempts: list[int] = []

    def save_after_rival(state: HeatState, etag: str | None) -> bool:
        attempts.append(1)
        rival = get_state()
        save_state(rival.model_copy(update={"current_heat": rival.current_heat + 1}))
        return real_save(state, etag)

    monkeypatch.setattr(heat_state, "save_state_if_unchanged", save_after_rival)
    return attempts


def test_save_state_if_unchanged_no_etag_no_document_upserts() -> None:
    state, etag = _versioned()
    assert etag is None

    saved = save_state_if_unchanged(state.model_copy(update={"current_heat": 5}), None)

    assert saved is True
    assert get_state().current_heat == 5


def test_save_state_if_unchanged_no_etag_overwrites_existing_document() -> None:
    save_state(HeatState(current_heat=9))

    saved = save_state_if_unchanged(HeatState(current_heat=2), None)

    assert saved is True
    assert get_state().current_heat == 2


def test_save_state_if_unchanged_matching_etag_writes() -> None:
    save_state(HeatState(current_heat=3))
    state, etag = _versioned()
    assert etag is not None

    saved = save_state_if_unchanged(state.model_copy(update={"current_heat": 4}), etag)

    assert saved is True
    assert get_state().current_heat == 4


def test_save_state_if_unchanged_stale_etag_returns_false_and_keeps_rival_write() -> None:
    save_state(HeatState(current_heat=3))
    state, stale_etag = _versioned()
    save_state(HeatState(current_heat=7))  # a rival moves the etag

    saved = save_state_if_unchanged(state.model_copy(update={"current_heat": 4}), stale_etag)

    assert saved is False
    assert get_state().current_heat == 7


def test_update_state_if_guard_true_applies_update_and_returns_new_state() -> None:
    save_state(HeatState(current_heat=1))

    result, applied = update_state_if(
        lambda state: state.current_heat == 1,
        lambda state: state.model_copy(update={"current_heat": 2}),
    )

    assert applied is True
    assert result.current_heat == 2
    assert get_state().current_heat == 2


def test_update_state_if_guard_false_returns_state_unapplied_without_writing() -> None:
    save_state(HeatState(current_heat=1))
    _, etag_before = _versioned()
    updates: list[HeatState] = []

    def update(state: HeatState) -> HeatState:
        updates.append(state)
        return state.model_copy(update={"current_heat": 99})

    result, applied = update_state_if(lambda state: False, update)

    assert applied is False
    assert result.current_heat == 1
    assert updates == []
    assert _versioned()[1] == etag_before


def test_update_state_if_lost_race_retries_and_applies_on_the_new_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_state(HeatState(current_heat=1))
    real_save = heat_state.save_state_if_unchanged
    attempts: list[int] = []

    def rival_only_first_time(state: HeatState, etag: str | None) -> bool:
        attempts.append(1)
        if len(attempts) == 1:
            save_state(HeatState(current_heat=10))
        return real_save(state, etag)

    monkeypatch.setattr(heat_state, "save_state_if_unchanged", rival_only_first_time)

    result, applied = update_state_if(
        lambda state: True,
        lambda state: state.model_copy(update={"current_heat": state.current_heat + 1}),
    )

    assert applied is True
    assert len(attempts) == 2
    assert result.current_heat == 11  # built on the rival's state, not the stale read


def test_update_state_if_retries_exhausted_returns_latest_state_unapplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_state(HeatState(current_heat=1))
    attempts = _always_lose_the_race(monkeypatch)

    result, applied = update_state_if(
        lambda state: True,
        lambda state: state.model_copy(update={"appg_min_games": 9}),
    )

    assert applied is False
    assert len(attempts) == 3
    assert result.current_heat == 4  # the rival's last write, as stored
    assert result.appg_min_games == DEFAULT_APPG_MIN_GAMES


def test_update_state_if_retries_exhausted_raise_on_conflict_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_state(HeatState(current_heat=1))
    attempts = _always_lose_the_race(monkeypatch)

    with pytest.raises(HeatStateConflictError):
        update_state_if(
            lambda state: True,
            lambda state: state.model_copy(update={"appg_min_games": 9}),
            raise_on_conflict=True,
        )

    assert len(attempts) == 3
    assert get_state().appg_min_games == DEFAULT_APPG_MIN_GAMES


def test_update_state_if_guard_false_with_raise_on_conflict_does_not_raise() -> None:
    save_state(HeatState(current_heat=1))

    _, applied = update_state_if(lambda state: False, lambda state: state, raise_on_conflict=True)

    assert applied is False
