/* ── Shuffled heat flow: server clock, cooldown countdown, vote to start,
   knockout labels and the Start Knockout hints ───────────────────────────
   Loaded after shuffled.js and before app.js. Everything that touches app.js
   globals (highlightedPlayer, playersCache, activateTab, ...) does so inside
   functions that run after all scripts have loaded.

   Player names are user-supplied: they reach the DOM through playerNameHtml()
   (escapes) or textContent, never through raw string concatenation. */

const VOTE_RETRY_DELAY_MS = 1000; // the server's Retry-After for a retryable 503
const COOLDOWN_TICK_MS = 250;
// Mirrors the backend's cooldown length (dal/heat_flow.py COOLDOWN_SECONDS). Only used
// when the server clock cannot be read (see serverClock): it bounds the display.
const COOLDOWN_SECONDS = 60;
// A heat poll that arrives later than this after the previous one cannot be used to
// time the moment a cooldown began.
const CLOCK_MAX_POLL_GAP_MS = 2500;
// Polls run every second, so a cooldown seen for the first time began ~half a poll ago.
const CLOCK_OBSERVATION_LAG_MS = 500;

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

// Date has one-second resolution (truncated), so the true instant is in the second
// that follows it.
function noteServerDateHeader(resp, receivedAtMs = Date.now()) {
  const raw = resp && resp.headers ? resp.headers.get("Date") : null;
  const serverMs = raw ? Date.parse(raw) : NaN;
  if (!Number.isFinite(serverMs)) return false;
  serverClock.offsetMs = serverMs + 500 - receivedAtMs;
  serverClock.source = "header";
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
    serverClock.offsetMs = startedAtMs + CLOCK_OBSERVATION_LAG_MS - receivedAtMs;
    serverClock.source = "transition";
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

function setTextIfChanged(el, text) {
  if (el && el.textContent !== text) el.textContent = text;
}

function paintCooldown() {
  if (heatFlow.cooldownEndsMs === null) return;
  const remaining = cooldownRemainingSeconds(
    heatFlow.cooldownEndsMs,
    serverNowMs(),
    serverClock.source !== "device",
  );
  setTextIfChanged(flowEl("heat-cooldown-time"), "Next heat in " + formatCountdown(remaining));
}

function stopCooldownTicker() {
  if (heatFlow.cooldownTicker !== null) {
    clearInterval(heatFlow.cooldownTicker);
    heatFlow.cooldownTicker = null;
  }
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
  paintCooldown();
  if (heatFlow.cooldownTicker === null) {
    heatFlow.cooldownTicker = setInterval(paintCooldown, COOLDOWN_TICK_MS);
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

// POST /heat/vote. A 503 means nothing was written: retry once after a second, then
// say so in plain words. Any other server error is shown verbatim.
async function postVote(playerId, vote) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    let resp;
    try {
      resp = await fetch(API_BASE_URL + "/heat/vote", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ player_id: playerId, vote }),
      });
    } catch (err) {
      console.warn("Vote failed:", err);
      throw new Error("Could not reach the server. Check your connection and try again.");
    }
    if (resp.status === 503) {
      if (attempt === 0) {
        await sleepMs(VOTE_RETRY_DELAY_MS);
        continue;
      }
      throw new Error("The server is busy right now. Please try your vote again in a moment.");
    }
    if (!resp.ok) throw new Error(await readErrorMessage(resp));
    noteServerDateHeader(resp);
    return resp.json();
  }
  throw new Error("The server is busy right now. Please try your vote again in a moment.");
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
  const requestId = nextHeatRequestId();
  try {
    const next = await postVote(selfId, !view.hasVoted);
    applyHeatInfoIfNewest(requestId, next);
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
    cooldownRemainingSeconds,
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
