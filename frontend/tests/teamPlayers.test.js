"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
require("./support/browserGlobals");
const {
  splitTeamName,
  nameForPlayerId,
  resolveTeamPlayers,
  teamPlayerNames,
  matchupHasPlayer,
  shuffledState,
} = require("../shuffled.js");

function setRoster(players) {
  globalThis.playersCache = players;
  shuffledState.stats.byId = new Map();
}

test("splitTeamName splits 'A & B' into two names when two are expected", () => {
  assert.deepEqual(splitTeamName("Alice & Bob", 2), ["Alice", "Bob"]);
});

test("splitTeamName keeps the whole label when the count does not match", () => {
  assert.deepEqual(splitTeamName("Tom & Jerry & Co & Bob", 2), ["Tom & Jerry & Co & Bob"]);
  assert.deepEqual(splitTeamName("Alice & Bob", 0), ["Alice & Bob"]);
});

test("nameForPlayerId prefers the stats name, then the roster, then null", () => {
  setRoster([{ id: "p1", name: "Roster Name" }]);
  assert.equal(nameForPlayerId("p1"), "Roster Name");
  shuffledState.stats.byId = new Map([["p1", { name: "Stats Name" }]]);
  assert.equal(nameForPlayerId("p1"), "Stats Name");
  assert.equal(nameForPlayerId("missing"), null);
});

test("resolveTeamPlayers resolves from the ids when the roster is loaded", () => {
  setRoster([
    { id: "p1", name: "Alice" },
    { id: "p2", name: "Bob" },
  ]);
  assert.deepEqual(resolveTeamPlayers("Alice & Bob", ["p1", "p2"]), [
    { id: "p1", name: "Alice" },
    { id: "p2", name: "Bob" },
  ]);
});

test("resolveTeamPlayers keeps a player whose own name contains ' & ' as one player", () => {
  setRoster([
    { id: "p1", name: "Tom & Jerry" },
    { id: "p2", name: "Bob" },
  ]);
  assert.deepEqual(resolveTeamPlayers("Tom & Jerry & Bob", ["p1", "p2"]), [
    { id: "p1", name: "Tom & Jerry" },
    { id: "p2", name: "Bob" },
  ]);
});

test("resolveTeamPlayers falls back to splitting the label when the roster is empty", () => {
  setRoster([]);
  assert.deepEqual(resolveTeamPlayers("Alice & Bob", ["p1", "p2"]), [
    { id: null, name: "Alice" },
    { id: null, name: "Bob" },
  ]);
});

test("resolveTeamPlayers fallback matches ids to the names it can resolve", () => {
  setRoster([{ id: "p2", name: "Bob" }]);
  assert.deepEqual(resolveTeamPlayers("Alice & Bob", ["p1", "p2"]), [
    { id: null, name: "Alice" },
    { id: "p2", name: "Bob" },
  ]);
});

test("resolveTeamPlayers keeps an ambiguous label as one unmatched player", () => {
  setRoster([]);
  assert.deepEqual(resolveTeamPlayers("Tom & Jerry & Bob", ["p1", "p2"]), [
    { id: null, name: "Tom & Jerry & Bob" },
  ]);
});

test("resolveTeamPlayers without ids returns the label as one player", () => {
  setRoster([]);
  assert.deepEqual(resolveTeamPlayers("Solo", undefined), [{ id: null, name: "Solo" }]);
});

test("teamPlayerNames returns just the names", () => {
  setRoster([
    { id: "p1", name: "Tom & Jerry" },
    { id: "p2", name: "Bob" },
  ]);
  assert.deepEqual(teamPlayerNames("Tom & Jerry & Bob", ["p1", "p2"]), ["Tom & Jerry", "Bob"]);
});

test("matchupHasPlayer finds a player on either team by id-resolved name", () => {
  setRoster([
    { id: "p1", name: "Tom & Jerry" },
    { id: "p2", name: "Bob" },
    { id: "p3", name: "Cleo" },
    { id: "p4", name: "Dan" },
  ]);
  const matchup = {
    team1_name: "Tom & Jerry & Bob",
    team1_player_ids: ["p1", "p2"],
    team2_name: "Cleo & Dan",
    team2_player_ids: ["p3", "p4"],
  };
  assert.equal(matchupHasPlayer(matchup, "Tom & Jerry"), true);
  assert.equal(matchupHasPlayer(matchup, "Dan"), true);
  assert.equal(matchupHasPlayer(matchup, "Tom"), false);
  assert.equal(matchupHasPlayer(matchup, ""), false);
});
