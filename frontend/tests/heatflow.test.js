"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
require("./support/browserGlobals");
const {
  adoptClockOffset,
  busyRetryDelayMs,
  clockWatch,
  cooldownRemainingSeconds,
  formatCountdown,
  knockoutSlotLabel,
  noteHeatForClock,
  noteServerDateHeader,
  parseServerTime,
  serverClock,
  upNextTitle,
  voteViewModel,
} = require("../heatflow.js");

function respWith(headers) {
  return { headers: { get: (name) => (name in headers ? headers[name] : null) } };
}

function resetClock() {
  serverClock.offsetMs = 0;
  serverClock.source = "device";
  clockWatch.heat = null;
  clockWatch.hadCooldown = false;
  clockWatch.seenAtMs = 0;
}

// ── Countdown formatting ────────────────────────────────────────────

test("formatCountdown pads minutes and seconds to mm:ss", () => {
  assert.equal(formatCountdown(0), "00:00");
  assert.equal(formatCountdown(7), "00:07");
  assert.equal(formatCountdown(59), "00:59");
  assert.equal(formatCountdown(60), "01:00");
  assert.equal(formatCountdown(125), "02:05");
  assert.equal(formatCountdown(600), "10:00");
});

test("cooldownRemainingSeconds rounds partial seconds up and never goes negative", () => {
  assert.equal(cooldownRemainingSeconds(10_000, 0, true), 10);
  assert.equal(cooldownRemainingSeconds(10_001, 0, true), 11);
  assert.equal(cooldownRemainingSeconds(10_000, 9_999, true), 1);
  assert.equal(cooldownRemainingSeconds(10_000, 10_000, true), 0);
  assert.equal(cooldownRemainingSeconds(10_000, 20_000, true), 0);
});

test("cooldownRemainingSeconds caps an unsynced clock at the 60 s cooldown", () => {
  const fiveMinutes = 5 * 60 * 1000;
  assert.equal(cooldownRemainingSeconds(fiveMinutes, 0, false), 60);
  assert.equal(cooldownRemainingSeconds(fiveMinutes, 0, true), 300);
  assert.equal(cooldownRemainingSeconds(30_000, 0, false), 30);
});

test("parseServerTime parses ISO strings and rejects anything else", () => {
  assert.equal(parseServerTime("2026-01-01T00:00:00Z"), Date.UTC(2026, 0, 1));
  assert.ok(Number.isNaN(parseServerTime("")));
  assert.ok(Number.isNaN(parseServerTime(null)));
  assert.ok(Number.isNaN(parseServerTime(12345)));
  assert.ok(Number.isNaN(parseServerTime("not a date")));
});

// ── Clock offset hysteresis ─────────────────────────────────────────

test("adoptClockOffset always takes the first sample of a source", () => {
  resetClock();
  assert.equal(adoptClockOffset(100, "header"), true);
  assert.deepEqual({ ...serverClock }, { offsetMs: 100, source: "header" });
});

test("adoptClockOffset ignores same-source jitter up to 1500 ms", () => {
  resetClock();
  adoptClockOffset(1000, "header");
  assert.equal(adoptClockOffset(1400, "header"), false);
  assert.equal(adoptClockOffset(-500, "header"), false); // exactly 1500 away
  assert.equal(serverClock.offsetMs, 1000);
});

test("adoptClockOffset follows a same-source move beyond 1500 ms", () => {
  resetClock();
  adoptClockOffset(1000, "header");
  assert.equal(adoptClockOffset(2501, "header"), true);
  assert.equal(serverClock.offsetMs, 2501);
});

test("adoptClockOffset lets a different source replace the offset even when close", () => {
  resetClock();
  adoptClockOffset(1000, "transition");
  assert.equal(adoptClockOffset(1000, "header"), true);
  assert.equal(serverClock.source, "header");
});

test("noteServerDateHeader adopts the Date header plus half a second", () => {
  resetClock();
  const received = 1_000_000;
  const dateHeader = "Thu, 01 Jan 2026 00:00:00 GMT";
  const expected = Date.UTC(2026, 0, 1) + 500 - received;
  assert.equal(noteServerDateHeader(respWith({ Date: dateHeader }), received), true);
  assert.equal(serverClock.offsetMs, expected);
  assert.equal(serverClock.source, "header");
});

test("noteServerDateHeader reports false when the header is missing or unreadable", () => {
  resetClock();
  assert.equal(noteServerDateHeader(respWith({}), 0), false);
  assert.equal(noteServerDateHeader(respWith({ Date: "garbage" }), 0), false);
  assert.equal(noteServerDateHeader(null, 0), false);
  assert.equal(serverClock.source, "device");
});

test("noteHeatForClock derives an offset from the poll that first shows a cooldown", () => {
  resetClock();
  const endsAt = "2026-01-01T00:01:00Z";
  const started = Date.parse(endsAt) - 60_000;
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: null }, 1_000_000);
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: endsAt }, 1_001_000);
  assert.equal(serverClock.source, "transition");
  assert.equal(serverClock.offsetMs, started + 500 - 1_001_000);
});

test("noteHeatForClock ignores a cooldown seen after a long poll gap", () => {
  resetClock();
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: null }, 1_000_000);
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: "2026-01-01T00:01:00Z" }, 1_003_000);
  assert.equal(serverClock.source, "device");
});

test("noteHeatForClock ignores a cooldown that was already running on the previous poll", () => {
  resetClock();
  const endsAt = "2026-01-01T00:01:00Z";
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: endsAt }, 1_000_000);
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: endsAt }, 1_001_000);
  assert.equal(serverClock.source, "device");
});

test("noteHeatForClock does not override a header-sourced clock", () => {
  resetClock();
  adoptClockOffset(42, "header");
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: null }, 1_000_000);
  noteHeatForClock({ current_heat: 3, cooldown_ends_at: "2026-01-01T00:01:00Z" }, 1_001_000);
  assert.deepEqual({ ...serverClock }, { offsetMs: 42, source: "header" });
});

// ── 503 retry delay ─────────────────────────────────────────────────

test("busyRetryDelayMs defaults to one second without a usable Retry-After", () => {
  assert.equal(busyRetryDelayMs(undefined), 1000);
  assert.equal(busyRetryDelayMs({}), 1000);
  assert.equal(busyRetryDelayMs(respWith({})), 1000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "soon" })), 1000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "-3" })), 1000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT" })), 1000);
});

test("busyRetryDelayMs honours a Retry-After in seconds", () => {
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "2" })), 2000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "0" })), 0);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "0.5" })), 500);
});

test("busyRetryDelayMs caps Retry-After at 5 seconds", () => {
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "5" })), 5000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "6" })), 5000);
  assert.equal(busyRetryDelayMs(respWith({ "Retry-After": "3600" })), 5000);
});

// ── Vote panel view model ───────────────────────────────────────────

function votingHeat(overrides = {}) {
  return {
    mode: "shuffled",
    phase: "regular",
    votes_required: 3,
    votes: ["p1"],
    cooldown_ends_at: null,
    timer_started_at: null,
    matchups: [
      { team1_player_ids: ["p1", "p2"], team2_player_ids: ["p3", "p4"], recorded: false },
    ],
    ...overrides,
  };
}

test("voteViewModel shows the panel while a shuffled heat waits for votes", () => {
  const view = voteViewModel(votingHeat(), null);
  assert.equal(view.isVisible, true);
  assert.equal(view.required, 3);
  assert.deepEqual(view.votes, ["p1"]);
  assert.equal(view.label, "Vote to start");
  assert.equal(view.hint, "");
  assert.equal(view.isBlocked, false);
  assert.equal(view.hasVoted, false);
});

test("voteViewModel hides the panel when voting does not apply", () => {
  const hidden = [
    votingHeat({ mode: "fixed" }),
    votingHeat({ votes_required: 0 }),
    votingHeat({ votes_required: "3" }),
    votingHeat({ matchups: [] }),
    votingHeat({ cooldown_ends_at: "2026-01-01T00:01:00Z" }),
    votingHeat({ timer_started_at: "2026-01-01T00:00:00Z" }),
    votingHeat({ phase: "complete" }),
    votingHeat({ matchups: [{ team1_player_ids: ["p1"], team2_player_ids: ["p2"], recorded: true }] }),
  ];
  for (const heat of hidden) assert.equal(voteViewModel(heat, null).isVisible, false);
});

test("voteViewModel treats a missing phase as regular and tolerates missing lists", () => {
  const view = voteViewModel({ mode: "shuffled", votes_required: 2 }, null);
  assert.equal(view.isVisible, false);
  assert.deepEqual(view.votes, []);
  const noPhase = votingHeat();
  delete noPhase.phase;
  assert.equal(voteViewModel(noPhase, null).isVisible, true);
});

test("voteViewModel offers withdrawing once this device has voted", () => {
  const view = voteViewModel(votingHeat(), "p1");
  assert.equal(view.hasVoted, true);
  assert.equal(view.label, "Withdraw vote");
  assert.equal(view.isBlocked, false);
});

test("voteViewModel blocks a selected player who is not in the heat", () => {
  const view = voteViewModel(votingHeat(), "p9");
  assert.equal(view.isBlocked, true);
  assert.equal(view.hasVoted, false);
  assert.equal(view.hint, "You are not playing in this heat, so you cannot vote.");
});

test("voteViewModel lets a player on either team vote", () => {
  assert.equal(voteViewModel(votingHeat(), "p2").isBlocked, false);
  assert.equal(voteViewModel(votingHeat(), "p4").isBlocked, false);
});

// ── Knockout labels ─────────────────────────────────────────────────

test("knockoutSlotLabel uses the server's knockout_round when it names a slot", () => {
  const matchup = { team1_player_ids: ["p1"] };
  assert.equal(knockoutSlotLabel({ knockout_round: "sf1" }, matchup), "SF1");
  assert.equal(knockoutSlotLabel({ knockout_round: "sf2" }, matchup), "SF2");
  assert.equal(knockoutSlotLabel({ knockout_round: "final" }, matchup), "Final");
});

test("knockoutSlotLabel prefers an explicit round (next_knockout_round) over the heat's own", () => {
  const heat = { knockout_round: "sf1", next_knockout_round: "final", phase: "semifinals" };
  assert.equal(knockoutSlotLabel(heat, { team1_player_ids: ["p1"] }, heat.next_knockout_round), "Final");
});

test("knockoutSlotLabel falls back to seeding when both semi-finals share a heat", () => {
  const heat = {
    knockout_round: "sf",
    phase: "semifinals",
    knockout_seed_player_ids: ["s1", "s2", "s3", "s4"],
  };
  const label = (id) => knockoutSlotLabel(heat, { team1_player_ids: [id] });
  assert.equal(label("s1"), "SF1");
  assert.equal(label("s4"), "SF1");
  assert.equal(label("s2"), "SF2");
  assert.equal(label("s3"), "SF2");
});

test("knockoutSlotLabel falls back to seeding when the round is missing", () => {
  const heat = { phase: "semifinals", knockout_seed_player_ids: ["s1", "s2", "s3", "s4"] };
  assert.equal(knockoutSlotLabel(heat, { team1_player_ids: ["s3"] }), "SF2");
});

test("knockoutSlotLabel says Semi-final when the seed cannot be placed", () => {
  const heat = { phase: "semifinals", knockout_seed_player_ids: ["s1", "s2", "s3", "s4"] };
  assert.equal(knockoutSlotLabel(heat, { team1_player_ids: ["other"] }), "Semi-final");
  assert.equal(knockoutSlotLabel(heat, {}), "Semi-final");
  assert.equal(knockoutSlotLabel({ phase: "semifinals" }, { team1_player_ids: ["s1"] }), "Semi-final");
});

test("knockoutSlotLabel names the final by phase and has no label in the regular phase", () => {
  assert.equal(knockoutSlotLabel({ phase: "finals" }, {}), "Final");
  assert.equal(knockoutSlotLabel({ phase: "complete" }, {}), "Final");
  assert.equal(knockoutSlotLabel({ phase: "regular" }, {}), null);
  assert.equal(knockoutSlotLabel({}, {}), null);
});

test("upNextTitle names the upcoming knockout round", () => {
  assert.equal(upNextTitle({ next_knockout_round: "sf1" }), "Up next: Semi-final 1");
  assert.equal(upNextTitle({ next_knockout_round: "sf2" }), "Up next: Semi-final 2");
  assert.equal(upNextTitle({ next_knockout_round: "sf" }), "Up next: Semi-finals");
  assert.equal(upNextTitle({ next_knockout_round: "final" }), "Up next: Final");
});

test("upNextTitle falls back to plain 'Up next' for an unknown or missing round", () => {
  assert.equal(upNextTitle({}), "Up next");
  assert.equal(upNextTitle({ next_knockout_round: "quarter" }), "Up next");
});
