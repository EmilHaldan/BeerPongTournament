// Minimal stand-ins for the globals the browser scripts expect, so their pure helpers
// load in Node. Required (never run as a test) before the script under test. Each test
// file runs in its own process under `node --test`, so nothing leaks between files.
"use strict";

// shuffled.js / heatflow.js poke at the DOM once at load; there is no DOM here.
globalThis.document = { getElementById: () => null };

// mode.js owns this constant (tests/mode.test.js pins it); heatflow.js reads it.
globalThis.MODE_SHUFFLED = "shuffled";

// app.js owns the roster; shuffled.js reads it through these two.
globalThis.playersCache = [];
globalThis._playerNameById = (players, playerId) => {
  const hit = players.find((p) => p.id === playerId);
  return hit ? hit.name : "";
};
