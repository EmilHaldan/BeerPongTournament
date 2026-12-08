"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
require("./support/browserGlobals");
const { escapeHtml } = require("../shuffled.js");

test("escapeHtml escapes ampersand, angle brackets and both quote kinds", () => {
  assert.equal(escapeHtml(`& < > " '`), "&amp; &lt; &gt; &quot; &#39;");
});

test("escapeHtml neutralises an attribute-breaking injection string", () => {
  const evil = `"><img src=x onerror=alert(1)>`;
  const out = escapeHtml(evil);
  assert.equal(out, "&quot;&gt;&lt;img src=x onerror=alert(1)&gt;");
  assert.doesNotMatch(out, /["<>]/);
  // Safe inside a double- and a single-quoted attribute value.
  const single = escapeHtml(`' onmouseover='alert(1)`);
  assert.doesNotMatch(single, /'/);
});

test("escapeHtml does not double-escape the entities it produces on one pass", () => {
  assert.equal(escapeHtml("&lt;"), "&amp;lt;");
});

test("escapeHtml returns an empty string for null and undefined", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
});

test("escapeHtml stringifies non-string values", () => {
  assert.equal(escapeHtml(0), "0");
  assert.equal(escapeHtml(42), "42");
});

test("escapeHtml leaves plain text and unicode untouched", () => {
  assert.equal(escapeHtml("Søren Ærø"), "Søren Ærø");
});
