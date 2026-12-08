"""Shuffled heat flow: cooldown, auto-advance and vote-to-start.

* When the last scheduled table of a regular-phase shuffled heat is scored,
  ``cooldown_ends_at`` is set 60 s ahead; the finished heat (with its scores)
  stays current until then.
* Once it has passed, the next ``GET /heat`` advances the heat exactly once. This is
  the one write a read may trigger (the Container App scales to zero, so there is no
  background worker). It is a guarded conditional write: it applies only while the
  heat the poller saw is still current, still fully scored and its cooldown is still
  due, and it is written with an etag condition, so concurrent polls cannot
  double-advance and a score deleted (or reset) during the cooldown cancels it.
  The same poll also starts a cooldown that ``on_score_recorded`` failed to set.
* Players in the current heat vote to start it (``POST /heat/vote``). The deciding
  vote starts the heat timer exactly like ``POST /heat/start-timer``.

Votes are separate documents (``dal/votes.py``). Everything here is written against
"the players in the current heat", so knockout heats vote by the same rules.

Functions import ``dal.heat`` lazily because ``dal.heat`` imports this module.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from beerpong_api.dal import shuffle, votes
from beerpong_api.dal.heat_schedule import advance_shuffled_state, refresh_schedule
from beerpong_api.dal.matches import list_matches
from beerpong_api.dal.players import get_player_by_id, list_players
from beerpong_api.db.models import HeatInfo, HeatState, MatchResult

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 60
# Same lead-in as POST /heat/start-timer: the clients run a 5-count before the clock starts.
TIMER_COUNTDOWN_SECONDS = 6
MIN_VOTES_REQUIRED = 2

NOT_SHUFFLED_MESSAGE = "voting is only available in Shuffled Teams mode"


class VotingError(Exception):
    """A vote was refused (HTTP 400)."""


class UnknownPlayerError(Exception):
    """The voting player does not exist (HTTP 404)."""


def utc_now() -> datetime:
    """Current server time (single seam so tests can move the clock)."""
    return datetime.now(UTC)


def timer_start_iso() -> str:
    """The timestamp a started heat timer counts down to (now plus the 5-count lead-in)."""
    return (utc_now() + timedelta(seconds=TIMER_COUNTDOWN_SECONDS)).isoformat()


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


def heat_player_ids(state: HeatState) -> list[str]:
    """Ids of every player seated in the current heat's lineup (sitters excluded)."""
    seen: dict[str, None] = {}
    for mu in state.stored_matchups:
        for pid in (*mu.team1_player_ids, *mu.team2_player_ids):
            seen.setdefault(pid)
    return list(seen)


def votes_required_for(vote_threshold_pct: int, heat_players: int) -> int:
    """Votes needed to start a heat of ``heat_players``: ``max(2, ceil(pct% of H))``, capped at H.

    Integer arithmetic: float ``pct / 100 * H`` rounds 70% of 10 up to 8.
    """
    if heat_players <= 0:
        return 0
    by_threshold = -(-vote_threshold_pct * heat_players // 100)
    return min(heat_players, max(MIN_VOTES_REQUIRED, by_threshold))


def is_heat_finished(state: HeatState, matches: list[MatchResult]) -> bool:
    """True when the heat has scheduled tables and every one of them has a score."""
    scheduled = {mu.table for mu in state.stored_matchups}
    return bool(scheduled) and scheduled <= shuffle.recorded_tables(matches, state.current_heat)


def _has_cooldown_flow(state: HeatState) -> bool:
    """Cooldown and auto-advance exist for the shuffled regular phase only."""
    return state.mode == "shuffled" and state.phase == "regular"


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _is_cooldown_due(state: HeatState) -> bool:
    if not _has_cooldown_flow(state) or state.cooldown_ends_at is None:
        return False
    ends_at = _parse_iso(state.cooldown_ends_at)
    if ends_at is None:
        logger.error("Unparseable cooldown_ends_at %r; ignoring it", state.cooldown_ends_at)
        return False
    return utc_now() >= ends_at


# ---------------------------------------------------------------------------
# View helpers (used by get_heat_info)
# ---------------------------------------------------------------------------


def votes_view(state: HeatState) -> tuple[list[str], int]:
    """``(voters, votes_required)`` for the current heat; empty outside shuffled mode."""
    if state.mode != "shuffled":
        return ([], 0)
    seated = heat_player_ids(state)
    seated_set = set(seated)
    voters = [pid for pid in votes.list_votes(state.current_heat) if pid in seated_set]
    return (voters, votes_required_for(state.vote_threshold_pct, len(seated)))


# ---------------------------------------------------------------------------
# Cooldown (set / clear on score events)
# ---------------------------------------------------------------------------


def on_score_recorded() -> None:
    """After a shuffled score is stored: start the cooldown once the heat is fully scored."""
    from beerpong_api.dal.heat import _get_heat_state  # pyright: ignore[reportPrivateUsage]

    _start_cooldown_if_finished(_get_heat_state())


def _start_cooldown_if_finished(snapshot: HeatState, *, healing: bool = False) -> None:
    """Start the cooldown when ``snapshot``'s heat is fully scored and none is running.

    Idempotent and guarded: the write applies only while that heat is still current,
    has no cooldown and is still fully scored. ``healing`` is the poll path: it skips a
    heat an admin deliberately set (``cooldown_suppressed_heat``); a fresh score never does.
    """
    from beerpong_api.dal.heat import _update_state_if  # pyright: ignore[reportPrivateUsage]

    if (
        not _has_cooldown_flow(snapshot)
        or snapshot.cooldown_ends_at is not None
        or not snapshot.stored_matchups
        or (healing and snapshot.cooldown_suppressed_heat == snapshot.current_heat)
        or not is_heat_finished(snapshot, list_matches())
    ):
        return
    expected_heat = snapshot.current_heat
    ends_at = (utc_now() + timedelta(seconds=COOLDOWN_SECONDS)).isoformat()

    def _guard(latest: HeatState) -> bool:
        return (
            _has_cooldown_flow(latest)
            and latest.current_heat == expected_heat
            and latest.cooldown_ends_at is None
            and is_heat_finished(latest, list_matches())
        )

    _, applied = _update_state_if(
        _guard, lambda latest: latest.model_copy(update={"cooldown_ends_at": ends_at})
    )
    if applied:
        # Voting is closed while the heat cools down; a stale tally would only mislead.
        votes.clear_votes()


def on_score_removed() -> None:
    """After a score is deleted: drop the cooldown if the heat is no longer fully scored."""
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        _update_state_if,  # pyright: ignore[reportPrivateUsage]
    )

    snapshot = _get_heat_state()
    if snapshot.cooldown_ends_at is None or is_heat_finished(snapshot, list_matches()):
        return
    expected_heat = snapshot.current_heat
    _update_state_if(
        lambda latest: latest.current_heat == expected_heat and latest.cooldown_ends_at is not None,
        lambda latest: latest.model_copy(update={"cooldown_ends_at": None}),
    )


# ---------------------------------------------------------------------------
# Auto-advance (the one GET-triggered write)
# ---------------------------------------------------------------------------


def auto_advance_if_due(snapshot: HeatState | None = None) -> bool:
    """Advance the shuffled heat if its cooldown has passed; True when this call did it.

    Guarded: the advance applies only while the heat observed here is still the
    current one, is still fully scored and its cooldown is still due, and the write
    carries an etag condition. A concurrent poll that already advanced, or a score
    deleted since the cooldown started, makes this a no-op.

    Also self-heals a finished heat that has no cooldown (``on_score_recorded`` gave
    up after losing the etag race): the cooldown is started here instead.

    ``snapshot`` is a heat state the caller just read (a poll shares one read between its
    self-healing steps); every write re-reads and guards against the latest state anyway.
    """
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        _update_state_if,  # pyright: ignore[reportPrivateUsage]
    )

    snapshot = _get_heat_state() if snapshot is None else snapshot
    if snapshot.cooldown_ends_at is None:
        # No-op unless the heat is finished (and was not rewound onto by an admin).
        _start_cooldown_if_finished(snapshot, healing=True)
        return False
    if _has_cooldown_flow(snapshot) and not is_heat_finished(snapshot, list_matches()):
        on_score_removed()  # a cooldown that outlived its scores (the clear was lost)
        return False
    if not _is_cooldown_due(snapshot):
        return False
    expected_heat = snapshot.current_heat

    def _guard(latest: HeatState) -> bool:
        return (
            latest.current_heat == expected_heat
            and _is_cooldown_due(latest)
            and is_heat_finished(latest, list_matches())
        )

    advanced, applied = _update_state_if(
        _guard,
        lambda latest: advance_shuffled_state(latest, list_players(), list_matches()),
    )
    if not applied:
        return False
    # Votes cast for the new heat in the gap since the write are valid; only older ones go.
    votes.clear_votes(before_heat=advanced.current_heat)
    refresh_schedule(draw_lineup=True)  # forecast for the heat after the one just promoted
    return True


# ---------------------------------------------------------------------------
# Vote to start
# ---------------------------------------------------------------------------


def cast_vote(player_id: str, vote: bool) -> HeatInfo:
    """Record (or withdraw) ``player_id``'s vote to start the current heat.

    Raises ``VotingError`` (HTTP 400): not shuffled mode, player not in the current
    heat, the tournament is complete, or the heat is cooling down. Raises ``UnknownPlayerError`` (404) for an
    unknown player. Once the heat timer is running further votes are ignored.
    The deciding vote starts the timer.
    """
    from beerpong_api.dal.heat import (
        _get_heat_state,  # pyright: ignore[reportPrivateUsage]
        get_heat_info,
    )

    state = _get_heat_state()
    if state.mode != "shuffled":
        raise VotingError(NOT_SHUFFLED_MESSAGE)
    if get_player_by_id(player_id) is None:
        raise UnknownPlayerError(f"Player '{player_id}' not found")
    if player_id not in heat_player_ids(state):
        raise VotingError("Only players in the current heat can vote")
    if state.phase == "complete":
        raise VotingError("Voting is closed: the tournament is complete")
    if state.cooldown_ends_at is not None:
        raise VotingError("Voting is closed while the next heat is cooling down")
    if state.heat_timer_started_at is not None:
        return get_heat_info()

    heat = state.current_heat
    if vote:
        votes.put_vote(heat, player_id)
    else:
        votes.remove_vote(heat, player_id)

    latest = _get_heat_state()
    if latest.current_heat != heat:
        # The heat moved on while this vote was in flight: it belongs to nobody.
        votes.remove_vote(heat, player_id)
        return get_heat_info()

    if vote:
        _start_timer_if_decided(latest)
    return get_heat_info()


def _start_timer_if_decided(state: HeatState) -> None:
    from beerpong_api.dal.heat import _update_state_if  # pyright: ignore[reportPrivateUsage]

    voters, required = votes_view(state)
    if required == 0 or len(voters) < required:
        return
    expected_heat = state.current_heat

    def _guard(latest: HeatState) -> bool:
        return (
            latest.current_heat == expected_heat
            and latest.cooldown_ends_at is None
            and latest.heat_timer_started_at is None
        )

    # A lost race raises (HTTP 503): the vote is stored, so the voter's retry re-decides it.
    _update_state_if(
        _guard,
        lambda latest: latest.model_copy(update={"heat_timer_started_at": timer_start_iso()}),
        raise_on_conflict=True,
    )
