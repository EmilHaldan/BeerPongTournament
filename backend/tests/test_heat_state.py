"""The heat-state leaf module: public accessors and the no-cycles guarantee."""

from __future__ import annotations

import ast
from pathlib import Path

from beerpong_api.dal import heat, heat_state
from beerpong_api.db.models import DEFAULT_APPG_MIN_GAMES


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
