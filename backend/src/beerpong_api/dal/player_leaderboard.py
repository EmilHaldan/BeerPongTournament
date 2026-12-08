"""DAL function for computing the per-player leaderboard (shuffled mode).

Each regular-phase match that carries player ids credits every player on a team with
that team's cups, plus 1 for a win / minus 1 for a loss (ties: cups only). Fixed-mode
matches carry no player ids and are therefore ignored.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from beerpong_api.dal.heat import (
    _get_heat_state,  # pyright: ignore[reportPrivateUsage] -- same-package accessor, as in dal/matches.py; public accessor deferred until story B reworks dal/heat.py
)
from beerpong_api.dal.matches import list_matches
from beerpong_api.dal.players import list_players
from beerpong_api.db.models import MatchResult, Player, PlayerLeaderboardEntry

logger = logging.getLogger(__name__)


@dataclass
class _PlayerTally:
    """Mutable accumulator for one player while the match history is folded."""

    games: int = 0
    wins: int = 0
    losses: int = 0
    total_cups: int = 0
    total_points: int = 0
    min_cups: int | None = None
    max_cups: int | None = None
    partners: set[str] = field(default_factory=set[str])

    def record(self, cups: int, points: int, outcome: int, partners: set[str]) -> None:
        self.games += 1
        self.total_cups += cups
        self.total_points += points
        if outcome > 0:
            self.wins += 1
        elif outcome < 0:
            self.losses += 1
        self.min_cups = cups if self.min_cups is None else min(self.min_cups, cups)
        self.max_cups = cups if self.max_cups is None else max(self.max_cups, cups)
        self.partners |= partners


def _credit_side(
    tallies: dict[str, _PlayerTally],
    player_ids: list[str],
    cups: int,
    outcome: int,
    orphan_ids: set[str],
) -> None:
    """Credit one team's players for a match; ``outcome`` is +1 win, -1 loss, 0 tie."""
    unique_ids = list(dict.fromkeys(player_ids))
    points = cups + outcome
    for player_id in unique_ids:
        tally = tallies.get(player_id)
        if tally is None:
            # Player no longer exists (DELETE /admin/players bypasses the delete guard).
            orphan_ids.add(player_id)
            continue
        partners = {other for other in unique_ids if other != player_id and other in tallies}
        tally.record(cups, points, outcome, partners)


def _fold_match(tallies: dict[str, _PlayerTally], match: MatchResult, orphan_ids: set[str]) -> None:
    if match.team1_score > match.team2_score:
        outcome1 = 1
    elif match.team1_score < match.team2_score:
        outcome1 = -1
    else:
        outcome1 = 0
    _credit_side(tallies, match.team1_player_ids, match.team1_score, outcome1, orphan_ids)
    _credit_side(tallies, match.team2_player_ids, match.team2_score, -outcome1, orphan_ids)


def _build_entry(
    player: Player, tally: _PlayerTally, appg_min_games: int
) -> PlayerLeaderboardEntry:
    games = tally.games
    has_appg = games > 0 and games >= appg_min_games
    return PlayerLeaderboardEntry(
        player_id=player.id,
        name=player.name,
        active=player.active,
        games=games,
        wins=tally.wins,
        losses=tally.losses,
        total_cups=tally.total_cups,
        total_points=tally.total_points,
        appg=tally.total_points / games if has_appg else None,
        wins_per_game=tally.wins / games if games else 0.0,
        avg_cups=tally.total_cups / games if games else 0.0,
        min_cups=tally.min_cups,
        max_cups=tally.max_cups,
        distinct_partners=len(tally.partners),
    )


def _sort_key(entry: PlayerLeaderboardEntry) -> tuple[int, float, int, float, int, str, str]:
    """Sort key: players with APPG first, then the documented tiebreak chain.

    Players without APPG compare on a constant in the APPG slot, so they fall through to
    ``total_points`` desc and the same tiebreaks.
    """
    return (
        0 if entry.appg is not None else 1,
        -(entry.appg or 0.0),
        -entry.total_points,
        -entry.wins_per_game,
        -entry.total_cups,
        entry.name.casefold(),
        entry.player_id,
    )


def compute_player_leaderboard(
    *,
    players: list[Player] | None = None,
    matches: list[MatchResult] | None = None,
    appg_min_games: int | None = None,
) -> list[PlayerLeaderboardEntry]:
    """Build the per-player leaderboard from the match history.

    ``players`` / ``matches`` / ``appg_min_games`` can be passed when the caller already
    loaded them (the heat view does); by default they are read from storage.

    - Only ``regular``-phase matches with player ids count (knockout and fixed-mode
      matches are skipped).
    - Every registered player is listed, inactive ones included (``active=False``);
      players without games get zeroed stats and ``appg=None``.
    - Player ids in match history that no longer exist are skipped (and logged).
    - ``appg`` = ``total_points / games`` once ``games >= appg_min_games``, else ``None``.
    """
    by_id = {player.id: player for player in (list_players() if players is None else players)}
    tallies = {player_id: _PlayerTally() for player_id in by_id}
    orphan_ids: set[str] = set()

    for match in list_matches() if matches is None else matches:
        if match.phase != "regular":
            continue
        _fold_match(tallies, match, orphan_ids)

    if orphan_ids:
        logger.warning(
            "Player leaderboard skipped %d unknown player id(s) found in match history: %s",
            len(orphan_ids),
            sorted(orphan_ids),
        )

    threshold = _get_heat_state().appg_min_games if appg_min_games is None else appg_min_games
    entries = [
        _build_entry(by_id[player_id], tally, threshold) for player_id, tally in tallies.items()
    ]
    entries.sort(key=_sort_key)
    return entries
