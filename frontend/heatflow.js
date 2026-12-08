/* ── Shuffled heat flow: server clock, cooldown countdown, vote to start,
   knockout labels and the Start Knockout hints ───────────────────────────
   Loaded after shuffled.js and before app.js. Everything that touches app.js
   globals (highlightedPlayer, playersCache, activateTab, ...) does so inside
   functions that run after all scripts have loaded.

   Player names are user-supplied: they reach the DOM through playerNameHtml()
   (escapes) or textContent, never through raw string concatenation. */

const BUSY_RETRY_DELAY_MS = 1000; // used when a 503 carries no readable Retry-After
const BUSY_RETRY_MAX_DELAY_MS = 5000; // never wait longer than this on a Retry-After
const COOLDOWN_TICK_MS = 250;
// Mirrors the backend's cooldown length (dal/heat_flow.py COOLDOWN_SECONDS). Only used
// when the server clock cannot be read (see serverClock): it bounds the display.
const COOLDOWN_SECONDS = 60;
// A heat poll that arrives later than this after the previous one cannot be used to
// time the moment a cooldown began.
const CLOCK_MAX_POLL_GAP_MS = 2500;
// Polls run every second, so a cooldown seen for the first time began ~half a poll ago.
const CLOCK_OBSERVATION_LAG_MS = 500;
// The Date header is truncated to whole seconds and every poll has its own latency, so
// two samples of the same clock differ by a few hundred ms. A new sample only replaces
// the current offset when it moves by more than this; otherwise the offset (and with it
// the countdown) stays put instead of repeating or skipping a second on every poll.
const CLOCK_RESYNC_THRESHOLD_MS = 1500;

// ── Server clock ─────────────────────────────────────────────────────
//
// Countdowns run on the server's time, not on the phone's. Two sources, best first:
//  1. "header": the response's Date header. Browsers only expose it to cross-origin
//     pages when the API lists it in Access-Control-Expose-Headers; otherwise it
//     reads as null and we fall through.
//  2. "transition": the poll that first shows `cooldown_ends_at` caught the cooldown
//     within about a poll of its start, so `ends - COOLDOWN_SECONDS` is the server's
//     "now" to within a second.
// Until one of them lands (a device that opens the app mid-cooldown) the device clock
// is used, and the display is capped at COOLDOWN_SECONDS so a wrong phone clock can
// never show "05:00".

const serverClock = { offsetMs: 0, source: "device" };
const clockWatch = { heat: null, hadCooldown: false, seenAtMs: 0 };

function serverNowMs() {
  return Date.now() + serverClock.offsetMs;
}

function parseServerTime(iso) {
  if (typeof iso !== "string" || iso === "") return NaN;
  return Date.parse(iso);
}

// Adopt an offset sample from `source`. The first sample of a source always lands;
// later samples of the same source only when the clock really moved (see
// CLOCK_RESYNC_THRESHOLD_MS).
function adoptClockOffset(offsetMs, source) {
  const isSameSource = serverClock.source === source;
  if (isSameSource && Math.abs(offsetMs - serverClock.offsetMs) <= CLOCK_RESYNC_THRESHOLD_MS) {
    return false;
  }
  serverClock.offsetMs = offsetMs;
  serverClock.source = source;
  return true;
}

// Date has one-second resolution (truncated), so the true instant is in the second
// that follows it.
function noteServerDateHeader(resp, receivedAtMs = Date.now()) {
  const raw = resp && resp.headers ? resp.headers.get("Date") : null;
  const serverMs = raw ? Date.parse(raw) : NaN;
  if (!Number.isFinite(serverMs)) return false;
  adoptClockOffset(serverMs + 500 - receivedAtMs, "header");
  return true;
}

function noteHeatForClock(heatInfo, receivedAtMs = Date.now()) {
  const endsMs = parseServerTime(heatInfo.cooldown_ends_at);
  const hasCooldown = Number.isFinite(endsMs);
  const followsPreviousPoll =
    clockWatch.heat === heatInfo.current_heat &&
    receivedAtMs - clockWatch.seenAtMs <= CLOCK_MAX_POLL_GAP_MS;
  if (hasCooldown && followsPreviousPoll && !clockWatch.hadCooldown && serverClock.source !== "header") {
    const startedAtMs = endsMs - COOLDOWN_SECONDS * 1000;
    adoptClockOffset(startedAtMs + CLOCK_OBSERVATION_LAG_MS - receivedAtMs, "transition");
  }
  clockWatch.heat = heatInfo.current_heat;
  clockWatch.hadCooldown = hasCooldown;
  clockWatch.seenAtMs = receivedAtMs;
}

// ── Cooldown countdown ───────────────────────────────────────────────

function cooldownRemainingSeconds(endsMs, nowMs, isClockSynced) {
  let remainingMs = endsMs - nowMs;
  if (!isClockSynced) remainingMs = Math.min(remainingMs, COOLDOWN_SECONDS * 1000);
  return Math.max(0, Math.ceil(remainingMs / 1000));
}

function formatCountdown(totalSeconds) {
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return String(minutes).padStart(2, "0") + ":" + String(seconds).padStart(2, "0");
}

const heatFlow = {
  cooldownEndsMs: null,
  cooldownTicker: null,
  announcedCooldown: null,
  isVoteBusy: false,
  isNeedSelfShown: false,
};

function flowEl(id) {
  return document.getElementById(id);
}

// Paints the countdown and returns the whole seconds left.
function paintCooldown() {
  if (heatFlow.cooldownEndsMs === null) return 0;
  const remaining = cooldownRemainingSeconds(
    heatFlow.cooldownEndsMs,
    serverNowMs(),
    serverClock.source !== "device",
  );
  setTextIfChanged(flowEl("heat-cooldown-time"), "Next heat in " + formatCountdown(remaining));
  return remaining;
}

function stopCooldownTicker() {
  if (heatFlow.cooldownTicker !== null) {
    clearInterval(heatFlow.cooldownTicker);
    heatFlow.cooldownTicker = null;
  }
}

function tickCooldown() {
  if (paintCooldown() <= 0) stopCooldownTicker();
}

// The countdown only needs repainting while the Heat tab is on screen; elsewhere (or
// once it reads 00:00) the 4 Hz ticker would just burn battery. The 1 s poll restarts
// it when the tab comes back.
function isHeatTabActive() {
  const tab = document.getElementById("tab-nextheat");
  return !!tab && tab.classList.contains("active");
}

function renderCooldown(heatInfo) {
  const block = flowEl("heat-cooldown");
  const live = flowEl("heat-cooldown-live");
  if (!block) return;
  const endsMs = heatInfo.mode === MODE_SHUFFLED ? parseServerTime(heatInfo.cooldown_ends_at) : NaN;
  if (!Number.isFinite(endsMs)) {
    if (heatInfo.cooldown_ends_at) console.warn("Unreadable cooldown_ends_at:", heatInfo.cooldown_ends_at);
    heatFlow.cooldownEndsMs = null;
    heatFlow.announcedCooldown = null;
    stopCooldownTicker();
    block.classList.add("hidden");
    setTextIfChanged(live, "");
    return;
  }
  heatFlow.cooldownEndsMs = endsMs;
  block.classList.remove("hidden");
  setTextIfChanged(flowEl("heat-cooldown-label"), `Heat ${heatInfo.current_heat} finished`);
  const secondsLeft = paintCooldown();
  if (secondsLeft <= 0 || !isHeatTabActive()) {
    stopCooldownTicker();
  } else if (heatFlow.cooldownTicker === null) {
    heatFlow.cooldownTicker = setInterval(tickCooldown, COOLDOWN_TICK_MS);
  }
  // Tell assistive tech once per cooldown; the per-second digits stay silent.
  if (heatFlow.announcedCooldown !== heatInfo.cooldown_ends_at) {
    heatFlow.announcedCooldown = heatInfo.cooldown_ends_at;
    const seconds = cooldownRemainingSeconds(endsMs, serverNowMs(), serverClock.source !== "device");
    setTextIfChanged(
      live,
      `Heat ${heatInfo.current_heat} finished. Next heat in ${seconds} seconds.`,
    );
  }
}

// ── Vote to start ────────────────────────────────────────────────────

// The player this device selected on the Players tab, as an id (null when nobody).
function selfPlayerId() {
  if (!highlightedPlayer) return null;
  const hit = (playersCache || []).find((p) => p.name === highlightedPlayer);
  return hit ? hit.id : null;
}

function heatPlayerIds(matchups) {
  return new Set(
    (matchups || []).flatMap((m) => [
      ...(m.team1_player_ids || []),
      ...(m.team2_player_ids || []),
    ]),
  );
}

// What the vote panel shows. Pure: takes the HeatInfo and who this device is.
function voteViewModel(heatInfo, selfId) {
  const matchups = heatInfo.matchups || [];
  const required = Number.isInteger(heatInfo.votes_required) ? heatInfo.votes_required : 0;
  const isHeatOver = matchups.length > 0 && matchups.every((m) => m.recorded);
  const isVisible =
    heatInfo.mode === MODE_SHUFFLED &&
    required > 0 &&
    matchups.length > 0 &&
    !heatInfo.cooldown_ends_at &&
    !heatInfo.timer_started_at &&
    (heatInfo.phase || "regular") !== "complete" &&
    !isHeatOver;
  const votes = heatInfo.votes || [];
  const isSelfSelected = selfId !== null;
  const isInHeat = isSelfSelected && heatPlayerIds(matchups).has(selfId);
  const hasVoted = isSelfSelected && votes.includes(selfId);
  const isBlocked = isSelfSelected && !isInHeat;
  return {
    isVisible,
    votes,
    required,
    hasVoted,
    isBlocked,
    label: hasVoted ? "Withdraw vote" : "Vote to start",
    hint: isBlocked ? "You are not playing in this heat, so you cannot vote." : "",
  };
}

function setVoteError(message) {
  setTextIfChanged(flowEl("vote-error"), message || "");
}

function showNeedSelf() {
  heatFlow.isNeedSelfShown = true;
  flowEl("vote-need-self").classList.remove("hidden");
  flowEl("vote-accept-btn").focus();
}

function hideNeedSelf() {
  heatFlow.isNeedSelfShown = false;
  flowEl("vote-need-self").classList.add("hidden");
}

function voterChipsHtml(votes) {
  if (votes.length === 0) return '<li class="voter-none">No votes yet</li>';
  return votes
    .map((id) => {
      const name = nameForPlayerId(id);
      return `<li class="voter-chip">${name === null ? "A player" : playerNameHtml(name)}</li>`;
    })
    .join("");
}

function renderVotePanel(heatInfo) {
  const panel = flowEl("vote-panel");
  if (!panel) return;
  const view = voteViewModel(heatInfo, selfPlayerId());
  panel.classList.toggle("hidden", !view.isVisible);
  if (!view.isVisible) {
    hideNeedSelf();
    setVoteError("");
    return;
  }
  if (selfPlayerId() !== null && heatFlow.isNeedSelfShown) hideNeedSelf();

  const btn = flowEl("vote-btn");
  setTextIfChanged(btn, view.label);
  const isUnavailable = view.isBlocked || heatFlow.isVoteBusy;
  btn.setAttribute("aria-disabled", isUnavailable ? "true" : "false");
  btn.setAttribute("aria-busy", heatFlow.isVoteBusy ? "true" : "false");
  btn.classList.toggle("is-withdraw", view.hasVoted);
  setTextIfChanged(flowEl("vote-hint"), view.hint);

  // One live region; its text only changes when the numbers change.
  const count = flowEl("vote-count");
  const visible = `${view.votes.length} / ${view.required} votes`;
  const spoken = `${view.votes.length} of ${view.required} votes`;
  if (count.dataset.spoken !== spoken) {
    count.dataset.spoken = spoken;
    count.innerHTML =
      `<span aria-hidden="true">${visible}</span><span class="sr-only">${spoken}</span>`;
  }
  setHtmlIfChanged(flowEl("vote-voters"), voterChipsHtml(view.votes));
  applyTeamHighlight();
}

const sleepMs = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const SERVER_BUSY_MESSAGE = "The server is busy right now. Please try again in a moment.";
const SERVER_UNREACHABLE_MESSAGE =
  "Could not reach the server. Check your connection and try again.";

// The server answers 400 "... changed while this was being applied. Reload and retry." (or
// "The bracket has already moved on. Reload the page.") when a score or another admin
// action landed while Start Knockout / Setup Next Heat was being applied. Nothing was
// written, so the right reaction is to reload what the page shows and ask for a retry.
// Keep in sync with CHANGED_MESSAGE and ALREADY_MOVED_ON_MESSAGE in
// backend/src/beerpong_api/dal/knockout.py (pinned by test_shuffled_knockout_edges.py).
const STATE_CHANGED_PATTERN = /changed while this was being applied|already moved on/i;
const STATE_CHANGED_NOTICE =
  "The tournament changed while this was being applied. The page has been refreshed; " +
  "check it and try again.";

function isStateChangedMessage(message) {
  return STATE_CHANGED_PATTERN.test(String(message || ""));
}

// Reload every view an admin action may have touched, then say so in plain words.
function reloadAfterStateChange(actionLabel) {
  loadHeatInfo();
  loadAdminHeatInfo();
  loadLeaderboard();
  showError(`${actionLabel}: ${STATE_CHANGED_NOTICE}`);
}

// How long to wait before the one retry: the server's Retry-After (seconds) when the
// browser lets us read it, otherwise one second. Bounded so a bad header cannot stall.
function busyRetryDelayMs(resp) {
  const raw = resp && resp.headers ? resp.headers.get("Retry-After") : null;
  const seconds = raw === null ? NaN : Number(raw);
  if (!Number.isFinite(seconds) || seconds < 0) return BUSY_RETRY_DELAY_MS;
  return Math.min(seconds * 1000, BUSY_RETRY_MAX_DELAY_MS);
}

// fetch() for the endpoints that can answer 503 (the server's per-heat lock was busy;
// nothing was written, so repeating the request is safe). Retries once, then throws an
// Error with a plain-words message. Every other status is returned for the caller to
// handle (readErrorMessage), and a network failure becomes a friendly Error too.
async function fetchRetryOnBusy(url, init) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    let resp;
    try {
      resp = await fetch(url, init);
    } catch (err) {
      console.warn("Request failed:", url, err);
      throw new Error(SERVER_UNREACHABLE_MESSAGE);
    }
    if (resp.status !== 503) return resp;
    if (attempt === 0) await sleepMs(busyRetryDelayMs(resp));
  }
  throw new Error(SERVER_BUSY_MESSAGE);
}

// POST /heat/vote. Sent as an explicit vote: true|false so a retry is idempotent.
async function postVote(playerId, vote) {
  const resp = await fetchRetryOnBusy(API_BASE_URL + "/heat/vote", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ player_id: playerId, vote }),
  });
  if (!resp.ok) throw new Error(await readErrorMessage(resp));
  noteServerDateHeader(resp);
  return resp.json();
}

async function handleVoteClick() {
  if (heatFlow.isVoteBusy) return;
  const heatInfo = shuffledState.heatInfo;
  if (!heatInfo) return;
  const selfId = selfPlayerId();
  if (selfId === null) {
    setVoteError("");
    showNeedSelf();
    return;
  }
  const view = voteViewModel(heatInfo, selfId);
  if (view.isBlocked) return;

  setVoteError("");
  heatFlow.isVoteBusy = true;
  renderVotePanel(heatInfo);
  try {
    const next = await postVote(selfId, !view.hasVoted);
    applyHeatInfoFromAction(next);
  } catch (err) {
    setVoteError(err.message);
  } finally {
    heatFlow.isVoteBusy = false;
    if (shuffledState.heatInfo) renderVotePanel(shuffledState.heatInfo);
  }
}

function wireVotePanel() {
  const btn = flowEl("vote-btn");
  const accept = flowEl("vote-accept-btn");
  if (!btn || !accept) return;
  btn.addEventListener("click", handleVoteClick);
  accept.addEventListener("click", () => {
    hideNeedSelf();
    activateTab("teams");
    setTeamsTabView("players");
    // The Accept button is gone: put keyboard / screen-reader focus on the Players
    // heading instead of letting it fall back to the top of the document.
    const heading = flowEl("players-heading");
    if (heading) heading.focus();
  });
}

// ── Knockout: SF1 / SF2 / Final labels and the Start Knockout hints ──

function isKnockoutPhase(heatInfo) {
  return heatInfo.mode === MODE_SHUFFLED && (heatInfo.phase || "regular") !== "regular";
}

const KNOCKOUT_ROUND_LABELS = { sf1: "SF1", sf2: "SF2", final: "Final" };
const KNOCKOUT_ROUND_TITLES = {
  sf1: "Semi-final 1",
  sf2: "Semi-final 2",
  sf: "Semi-finals",
  final: "Final",
};

// The bracket slot of a tile. The server names the round (`knockout_round` for the
// current heat, `next_knockout_round` for next_matchups): sf1 / sf2 / final label the
// tile directly. "sf" (both semi-finals share a heat) or a missing round fall back to
// the seeding: SF1 is seed 1 v seed 4, SF2 is seed 2 v seed 3.
function knockoutSlotLabel(heatInfo, matchup, round = heatInfo.knockout_round) {
  if (KNOCKOUT_ROUND_LABELS[round]) return KNOCKOUT_ROUND_LABELS[round];
  const phase = heatInfo.phase || "regular";
  if (phase === "finals" || phase === "complete") return "Final";
  if (phase !== "semifinals") return null;
  const seeds = heatInfo.knockout_seed_player_ids || [];
  const seedIndex = seeds.indexOf((matchup.team1_player_ids || [])[0]);
  if (seedIndex === 0 || seedIndex === 3) return "SF1";
  if (seedIndex === 1 || seedIndex === 2) return "SF2";
  return "Semi-final";
}

// "Up next: Semi-final 2" while a bracket runs.
function upNextTitle(heatInfo) {
  const round = KNOCKOUT_ROUND_TITLES[heatInfo.next_knockout_round];
  return round ? `Up next: ${round}` : "Up next";
}

function renderKnockoutHints(heatInfo) {
  const blockedEl = flowEl("knockout-blocked");
  const warningEl = flowEl("knockout-warning");
  if (!blockedEl || !warningEl) return;
  const isShuffledRegular =
    heatInfo.mode === MODE_SHUFFLED && (heatInfo.phase || "regular") === "regular";
  const blocked =
    isShuffledRegular && !heatInfo.knockout_allowed ? heatInfo.knockout_blocked_reason || "" : "";
  const warning = isShuffledRegular ? heatInfo.knockout_warning || "" : "";
  setTextIfChanged(blockedEl, blocked);
  setTextIfChanged(warningEl, warning);
}

// The Champion banner text. Shuffled mode names one player; fixed keeps its own wording.
function championText(heatInfo) {
  return heatInfo.champion ? `\u{1F3C6} Champion: ${heatInfo.champion}` : null;
}

function initHeatFlow() {
  wireVotePanel();
}

if (typeof document !== "undefined") initHeatFlow();

// Node smoke tests load the pure helpers through here; browsers have no `module`.
if (typeof module !== "undefined") {
  module.exports = {
    adoptClockOffset,
    clockWatch,
    cooldownRemainingSeconds,
    busyRetryDelayMs,
    formatCountdown,
    noteHeatForClock,
    noteServerDateHeader,
    serverClock,
    voteViewModel,
    knockoutSlotLabel,
    upNextTitle,
    parseServerTime,
  };
}
