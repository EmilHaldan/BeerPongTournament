"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

// mode.js cannot load without a DOM; heatflow.js only needs this one constant, which
// tests/support/browserGlobals.js copies. Pin the copy to the source.
test("browserGlobals MODE_SHUFFLED matches the constant in mode.js", () => {
  require("./support/browserGlobals");
  const source = fs.readFileSync(path.join(__dirname, "..", "mode.js"), "utf8");
  const match = /^const MODE_SHUFFLED = "([^"]+)";/m.exec(source);
  assert.ok(match, "MODE_SHUFFLED declaration not found in mode.js");
  assert.equal(globalThis.MODE_SHUFFLED, match[1]);
});
