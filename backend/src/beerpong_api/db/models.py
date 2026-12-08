"""Pydantic models for the beerpong API."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Tournament mode + per-mode defaults (single source of truth)
# ---------------------------------------------------------------------------

TournamentMode = Literal["fixed", "shuffled"]

# Shuffled 1v1 knockout: which bracket round a heat holds. ``sf`` is both semi-finals in one
# shared heat (two or more tables); ``sf1`` / ``sf2`` are single semi-finals on one table.
KnockoutRound = Literal["sf1", "sf2", "sf", "final"]

# Shown to the client whenever a knockout game ends level (both modes, every entry point).
KNOCKOUT_TIE_MESSAGE = (
    "Knockout matches cannot end in a tie — play sudden death until someone scores."
)
TOURNAMENT_MODES: tuple[TournamentMode, ...] = ("fixed", "shuffled")

# A fresh / empty state container starts in Shuffled mode.
DEFAULT_MODE: TournamentMode = "shuffled"
DEFAULT_TIMER_SECONDS = 600  # 10 minutes, both modes
DEFAULT_MAX_CUPS = 6  # both modes
DEFAULT_APPG_MIN_GAMES = 3
DEFAULT_VOTE_THRESHOLD_PCT = 50
# Tables differ per mode: Shuffled plays on one table, Fixed on three.
DEFAULT_TABLES_BY_MODE: dict[TournamentMode, int] = {"shuffled": 1, "fixed": 3}

# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class MatchCreate(BaseModel):
    """Payload for creating a new match result."""

    team1_name: str = Field(..., min_length=1, max_length=100, description="Name of team 1")
    team2_name: str = Field(..., min_length=1, max_length=100, description="Name of team 2")
    team1_score: int = Field(
        ..., ge=0, description="Score of team 1 (upper bound enforced server-side)"
    )
    team2_score: int = Field(
        ..., ge=0, description="Score of team 2 (upper bound enforced server-side)"
    )
    heat: int = Field(1, ge=0, description="Heat count for the match")
    phase: str = Field(
        default="regular",
        description="Tournament phase at match time (regular | semifinals | finals)",
    )
    table: int | None = Field(default=None, ge=1, description="Table the match was played on")
    team1_player_ids: list[str] = Field(
        default_factory=list, description="Player ids on team 1 (shuffled mode; empty in fixed)"
    )
    team2_player_ids: list[str] = Field(
        default_factory=list, description="Player ids on team 2 (shuffled mode; empty in fixed)"
    )


class MatchResult(BaseModel):
    """A persisted match result."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    created_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
    )
    team1_name: str
    team2_name: str
    team1_score: int
    team2_score: int
    heat: int = 1
    phase: str = "regular"
    table: int | None = None
    team1_player_ids: list[str] = Field(default_factory=list)
    team2_player_ids: list[str] = Field(default_factory=list)
    tournament_id: str = Field(default="default", alias="tournamentId")

    model_config = {"populate_by_name": True}


class LeaderboardEntry(BaseModel):
    """One row of the leaderboard."""

    team_name: str
    total_score: int = 0
    total_wins: int = 0
    total_loss: int = 0
    total_matches: int = 0


class PlayerLeaderboardEntry(BaseModel):
    """One row of the per-player leaderboard (shuffled mode).

    ``total_points`` per game is the player's team cups plus 1 for a win / minus 1 for a
    loss (ties: cups only). ``appg`` (average points per game) is ``None`` until the player
    has reached ``appg_min_games`` games. ``min_cups`` / ``max_cups`` are ``None`` when the
    player has no games yet.
    """

    player_id: str
    name: str
    active: bool = True
    games: int = 0
    wins: int = 0
    losses: int = 0
    total_cups: int = 0
    total_points: int = 0
    appg: float | None = None
    wins_per_game: float = 0.0
    avg_cups: float = 0.0
    min_cups: int | None = None
    max_cups: int | None = None
    distinct_partners: int = 0


class HeatState(BaseModel):
    """Persisted state tracking the current heat number and game settings."""

    id: str = "heat_state"
    current_heat: int = 1
    stored_matchups: list[HeatMatchup] = []
    sitting_out: list[str] = []
    heat_timer_started_at: str | None = None
    timer_duration: int = DEFAULT_TIMER_SECONDS
    tables: int = DEFAULT_TABLES_BY_MODE[DEFAULT_MODE]
    max_cups: int = DEFAULT_MAX_CUPS
    mode: TournamentMode = DEFAULT_MODE
    appg_min_games: int = DEFAULT_APPG_MIN_GAMES
    vote_threshold_pct: int = DEFAULT_VOTE_THRESHOLD_PCT
    phase: str = "regular"
    knockout_seeds: list[str] = []
    # Shuffled 1v1 knockout: ids of the seeded players (parallel to ``knockout_seeds``, which
    # carries their display names) and the bracket matchups still waiting for their own heat
    # (the second semi-final when only one table plays). Both empty outside that knockout.
    knockout_seed_player_ids: list[str] = []
    knockout_pending: list[HeatMatchup] = []
    frozen: bool = False
    # Persisted next-heat forecast (both modes). ``forecast_key`` fingerprints the
    # inputs the forecast was computed from, so a stale forecast is never served
    # or promoted. In shuffled mode ``sitting_out`` / ``next_sitting_out`` hold
    # player ids; in fixed mode they hold team names.
    next_matchups: list[HeatMatchup] = []
    next_sitting_out: list[str] = []
    forecast_key: str | None = None
    # Shuffled regular phase: set (server time, ISO 8601) when the last scheduled table of the
    # heat is scored; the finished heat stays current until then. Votes live in their own
    # documents (see ``dal/votes.py``), never on this document.
    cooldown_ends_at: str | None = None
    # Heat an admin rewound onto with POST /heat/set: a poll must not restart its cooldown.
    cooldown_suppressed_heat: int | None = None
    tournament_id: str = Field(default="default", alias="tournamentId")

    model_config = {"populate_by_name": True}


class HeatMatchup(BaseModel):
    """A single matchup for a heat round."""

    team1_name: str
    team2_name: str
    team1_points: int = 0
    team2_points: int = 0
    team1_score: int | None = None
    team2_score: int | None = None
    recorded: bool = False
    winner: str | None = None
    table: int | None = None
    team1_player_ids: list[str] = []
    team2_player_ids: list[str] = []


class HeatInfo(BaseModel):
    """Full heat information returned by the API."""

    current_heat: int
    matchups: list[HeatMatchup] = []
    teams_recorded: list[str] = []
    teams_not_recorded: list[str] = []
    teams_sitting_out: list[str] = []
    timer_duration: int = DEFAULT_TIMER_SECONDS
    timer_started_at: str | None = None
    tables: int = DEFAULT_TABLES_BY_MODE[DEFAULT_MODE]
    max_cups: int = DEFAULT_MAX_CUPS
    mode: TournamentMode = DEFAULT_MODE
    appg_min_games: int = DEFAULT_APPG_MIN_GAMES
    vote_threshold_pct: int = DEFAULT_VOTE_THRESHOLD_PCT
    phase: str = "regular"
    knockout_seeds: list[str] = []
    # Shuffled mode: ids of the seeded players, in ``knockout_seeds`` order (empty otherwise).
    knockout_seed_player_ids: list[str] = []
    frozen: bool = False
    wrap_up_allowed: bool = False
    knockout_allowed: bool = False
    # Shuffled regular phase: why ``knockout_allowed`` is false (the same text a
    # POST /admin/start-knockout 400 carries); null when allowed or in any other phase / mode.
    knockout_blocked_reason: str | None = None
    # Shuffled mode: ids of the players sitting out the current / next heat
    # (``teams_sitting_out`` / ``next_sitting_out`` carry their display names).
    sitting_out_player_ids: list[str] = []
    next_sitting_out_player_ids: list[str] = []
    # Regular phase: the forecast for the next heat (both modes); subject to change. Shuffled
    # bracket phases: the semi-final still waiting for its own heat (``next_knockout_round``
    # says which), empty otherwise.
    next_matchups: list[HeatMatchup] = []
    next_sitting_out: list[str] = []
    # Shuffled mode: server timestamp the finished heat auto-advances at (null otherwise),
    # ids of the current heat's players who voted to start, and how many votes start it.
    cooldown_ends_at: str | None = None
    votes: list[str] = []
    votes_required: int = 0
    # Shuffled regular phase: text warning when the active players have not all played the same
    # number of games. Informational only; it never blocks starting the knockout.
    knockout_warning: str | None = None
    # Shuffled mode, phase "complete": the single-player champion (display name and id). Null
    # right after the Final is stored if its completing write was lost (the ``POST /matches``
    # still succeeds); the next ``GET /heat`` finishes the tournament and sets it.
    champion: str | None = None
    champion_player_id: str | None = None
    # Shuffled 1v1 knockout only (null in the regular phase and in fixed mode): the bracket
    # round of the current heat's matchups (``complete`` still reports ``final``), and the
    # round ``next_matchups`` holds while a bracket runs (``sf2`` with one table, else null).
    knockout_round: KnockoutRound | None = None
    next_knockout_round: KnockoutRound | None = None


# ---------------------------------------------------------------------------
# Team models
# ---------------------------------------------------------------------------


class TeamCreate(BaseModel):
    """Payload for creating a new team.

    Phase 3: the ``members`` field of raw strings is replaced by ``member_ids``
    — a list of ``Player.id`` references. Zero to three ids are permitted so
    that admins can create an empty team awaiting assignment, or a 1-member
    late-walk-in team. CSV uploads enforce the 2–3 member rule separately.
    """

    name: str = Field(..., min_length=1, max_length=100, description="Team name")
    member_ids: list[str] = Field(
        default_factory=list,
        max_length=3,
        description="Player.id references; 0-3 permitted at the model level",
    )


class Team(BaseModel):
    """A persisted team.

    Phase 3: the legacy ``members: list[str]`` field is removed entirely. The
    canonical roster lives in ``member_ids`` (Player.id references), and each
    referenced Player carries a back-reference via ``Player.team_id``.
    """

    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    member_ids: list[str] = Field(default_factory=list, max_length=3)
    created_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
    )
    tournament_id: str = Field(default="default", alias="tournamentId")

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# Player models
# ---------------------------------------------------------------------------


class PlayerCreate(BaseModel):
    """Payload for creating a new player."""

    name: str = Field(..., min_length=1, max_length=100, description="Player name")


class Player(BaseModel):
    """A persisted player.

    Phase 3: ``team_id`` is a scalar back-reference to the Team a player is on.
    ``None`` means unassigned. The canonical roster is ``Team.member_ids``;
    this field is the maintained inverse for O(1) lookups.
    """

    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    team_id: str | None = None
    active: bool = True
    created_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
    )
    tournament_id: str = Field(default="default", alias="tournamentId")

    model_config = {"populate_by_name": True}


class PlayerActiveUpdate(BaseModel):
    """Payload for enabling / disabling a player (excluded from scheduling when inactive)."""

    active: bool


class PlayerTeamAssignment(BaseModel):
    """Payload for assigning (or un-assigning) a player to/from a team."""

    team_id: str | None = None


class ModeUpdate(BaseModel):
    """Payload for switching tournament mode. Unknown / missing mode is rejected with 400."""

    mode: str = ""


class AppgMinGamesUpdate(BaseModel):
    """Payload for the APPG minimum-games setting. Out-of-range / missing count -> 400."""

    count: int | None = None


class HeatVote(BaseModel):
    """Payload for casting or withdrawing a vote to start the current heat."""

    player_id: str = Field(..., min_length=1, description="Player casting the vote")
    vote: bool = Field(..., description="True casts the vote, False withdraws it")


class VoteThresholdUpdate(BaseModel):
    """Payload for the vote-to-start threshold percentage. Out-of-range / missing -> 400."""

    pct: int | None = None


# ---------------------------------------------------------------------------
# CSV import models
# ---------------------------------------------------------------------------


class ImportError(BaseModel):  # noqa: N818 - domain name, not a Python exception
    """A single validation error encountered while parsing an import CSV."""

    row: int
    reason: str


class ImportSummary(BaseModel):
    """Outcome of a CSV upload — real or dry-run."""

    created_teams: list[str] = Field(default_factory=list)
    created_players: list[str] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    replaced_count: int = 0
    errors: list[ImportError] = Field(default_factory=list)
    dry_run: bool
