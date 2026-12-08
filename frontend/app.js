/* ── Beer Pong Tournament – Frontend JS ────────────────────────────── */

// Current matchups cache (populated from heat info)
let currentMatchups = [];
let currentSittingOut = [];
let matchesCache = [];
// Matchup cards are re-rendered on every /heat poll (1s), which wipes the DOM
// expansion state. Track which matchup keys the user has expanded so we can
// re-apply the state after each render.
const expandedMatchups = new Set();

function _matchupKey(a, b) {
  return [a, b].sort().join("~~");
}

// Delegated toggle for expanding a matchup card on click. Registered once on
// the Heat tab container; re-rendering the inner markup doesn't detach it.
(() => {
  const container = document.getElementById("heat-matchups");
  if (!container) return;
  const toggleCard = (card) => {
    const key = card.getAttribute("data-matchup-key");
    if (!key) return;
    if (expandedMatchups.has(key)) expandedMatchups.delete(key);
    else expandedMatchups.add(key);
    syncExpandedCards(container);
  };
  // Each card's header is a real <button>: click, Enter and Space all arrive as a
  // click on it, so no key handling is needed. The stats panel is a sibling and
  // does not toggle when clicked (text can be selected / read there).
  container.addEventListener("click", (e) => {
    const toggle = e.target.closest(".matchup-toggle");
    if (!toggle || !container.contains(toggle)) return;
    const card = toggle.closest(".matchup-card");
    if (card) toggleCard(card);
  });
})();

// Coin-flip spin for the Heat tab's MLB-style logo. Click the heat-display
// card → the background logo rotates 900° (2.5 turns) on the Y axis and
// settles on the mirrored side. Each subsequent click repeats, so the logo
// alternates between its two orientations.
(() => {
  const display = document.querySelector("#tab-nextheat .heat-display");
  if (!display) return;
  let rot = 0;
  display.addEventListener("click", () => {
    rot += 900;
    display.style.setProperty("--flip-rot", rot + "deg");
  });
})();

function _teamCupStats(teamName) {
  const scores = [];
  for (const m of matchesCache || []) {
    if (m.team1_name === teamName) scores.push(m.team1_score);
    else if (m.team2_name === teamName) scores.push(m.team2_score);
  }
  const n = scores.length;
  if (n === 0) return { avg: 0, stdev: 0, min: 0, max: 0, n: 0 };
  const sum = scores.reduce((a, b) => a + b, 0);
  const avg = sum / n;
  const min = Math.min(...scores);
  const max = Math.max(...scores);
  if (n === 1) return { avg, stdev: 0, min, max, n };
  const variance = scores.reduce((s, x) => s + (x - avg) ** 2, 0) / n;
  return { avg, stdev: Math.sqrt(variance), min, max, n };
}

// Knockout bracket roster — names still active in the bracket. Empty when the
// tournament is in regular phase; populated by renderHeatInfo during SF/F.
let knockoutActiveTeams = [];

// Timer state
let timerInterval = null;
let buzzerPlayed = false;
let bellPlayed = false;
let countdownSoundsPlayed = new Set(); // track which countdown numbers already played
let lastTimerStartedAt = null; // Track timer state to detect new timer starts
let heatPollInterval = null;
let registerPollInterval = null;
let boardPollInterval = null;

// "My team" highlight — persisted to localStorage, self-heals post-roster-change.
let highlightedTeam = null;
let highlightedPlayer = null;

// Cache of the most recently fetched teams + players. Populated by
// loadTeamsAndPlayers() and consumed by render helpers, the dropdowns, and the
// highlight handlers when they need to resolve a player -> team lookup.
let teamsCache = [];
let playersCache = [];

const HIGHLIGHT_TEAM_KEY = "beerpong.highlightedTeam";
const HIGHLIGHT_PLAYER_KEY = "beerpong.highlightedPlayer";

// Shared AudioContext – unlocked on first user interaction
let sharedAudioCtx = null;
function getAudioCtx() {
  if (!sharedAudioCtx || sharedAudioCtx.state === "closed") {
    sharedAudioCtx = new (window.AudioContext || window.webkitAudioContext)();
  }
  if (sharedAudioCtx.state === "suspended") {
    sharedAudioCtx.resume();
  }
  return sharedAudioCtx;
}

// Unlock audio on first user interaction (tap/click anywhere)
document.addEventListener("click", function unlockAudio() {
  getAudioCtx();
  document.removeEventListener("click", unlockAudio);
}, { once: true });

// Play a countdown beep (constant 900Hz tone)
function playCountdownBeep(number) {
  try {
    const ctx = getAudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "sine";
    osc.frequency.value = 900;
    gain.gain.value = 0;
    osc.connect(gain);
    gain.connect(ctx.destination);
    const t = ctx.currentTime;
    gain.gain.setValueAtTime(0, t);
    gain.gain.linearRampToValueAtTime(0.7, t + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.01, t + 0.4);
    osc.start(t);
    osc.stop(t + 0.45);
  } catch (e) {
    console.warn("Countdown beep not supported", e);
  }
}

// Play a boxing ring bell – 4 consecutive "ding" sounds
function playBell() {
  try {
    const ctx = getAudioCtx();
    const dingCount = 4;
    const dingSpacing = 0.3; // seconds between dings

    for (let i = 0; i < dingCount; i++) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 1200; // high metallic bell tone
      gain.gain.value = 0;
      osc.connect(gain);
      gain.connect(ctx.destination);

      const t = ctx.currentTime + i * dingSpacing;
      // Sharp attack, quick decay like a struck bell
      gain.gain.setValueAtTime(0, t);
      gain.gain.linearRampToValueAtTime(0.9, t + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.01, t + 0.2);
      osc.start(t);
      osc.stop(t + 0.25);
    }
  } catch (e) {
    console.warn("Bell sound not supported", e);
  }
}

// Play a loud buzzer sound using Web Audio API
function playBuzzer() {
  if (buzzerPlayed) return;
  buzzerPlayed = true;
  try {
    const ctx = getAudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = "square";
    osc.frequency.value = 220;
    gain.gain.value = 0.8;
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    // Three short buzzes
    setTimeout(() => { gain.gain.value = 0; }, 300);
    setTimeout(() => { gain.gain.value = 0.8; }, 500);
    setTimeout(() => { gain.gain.value = 0; }, 800);
    setTimeout(() => { gain.gain.value = 0.8; }, 1000);
    setTimeout(() => { gain.gain.value = 0; osc.stop(); }, 1300);
  } catch (e) {
    console.warn("Buzzer sound not supported", e);
  }
}

function updateTimerDisplay(timerStartedAt, timerDuration) {
  const timerBlock = document.getElementById("heat-timer-block");
  const timerEl = document.getElementById("heat-timer");
  const timerLabel = timerBlock.querySelector(".heat-number-label");
  if (!timerStartedAt || !Number.isFinite(timerDuration)) {
    timerBlock.classList.add("hidden");
    if (timerInterval) { clearInterval(timerInterval); timerInterval = null; }
    buzzerPlayed = false;
    bellPlayed = false;
    countdownSoundsPlayed.clear();
    return;
  }

  timerBlock.classList.remove("hidden");
  const startMs = new Date(timerStartedAt).getTime();
  const endMs = startMs + timerDuration * 1000;

  function tick() {
    const now = Date.now();
    const preStartRemaining = startMs - now;

    if (preStartRemaining > 0) {
      // ── Pre-start countdown phase (5, 4, 3, 2, 1) ──
      const countNum = Math.ceil(preStartRemaining / 1200);
      timerLabel.innerHTML = "Get<br>Ready!";
      timerEl.textContent = countNum;
      timerEl.classList.remove("timer-expired");
      timerEl.classList.add("timer-countdown");

      // Play escalating beep for each number (once)
      if (!countdownSoundsPlayed.has(countNum)) {
        countdownSoundsPlayed.add(countNum);
        playCountdownBeep(countNum);
      }
      return;
    }

    // ── Timer just started – play bell once ──
    if (!bellPlayed) {
      bellPlayed = true;
      timerEl.classList.remove("timer-countdown");
      timerLabel.innerHTML = "Time<br>Remaining";
      playBell();
    }

    // ── Normal countdown phase ──
    const remaining = Math.max(0, endMs - now);
    const totalSec = Math.ceil(remaining / 1000);
    const min = Math.floor(totalSec / 60);
    const sec = totalSec % 60;
    timerEl.textContent = String(min).padStart(2, "0") + ":" + String(sec).padStart(2, "0");

    if (remaining <= 0) {
      timerEl.textContent = "00:00";
      timerEl.classList.add("timer-expired");
      playBuzzer();
      if (timerInterval) { clearInterval(timerInterval); timerInterval = null; }
    } else {
      timerEl.classList.remove("timer-expired");
    }
  }

  tick();
  if (timerInterval) clearInterval(timerInterval);
  timerInterval = setInterval(tick, 100);
}

// Tab switching. The header nav and the mobile bottom nav both carry every tab,
// so a tab is activated by name (not by the button that was clicked): both copies
// light up, and code can switch tabs without a click.
function activateTab(tab) {
  document.querySelectorAll(".tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-content").forEach((s) => s.classList.remove("active"));
  document.getElementById("tab-" + tab).classList.add("active");

  // The cooldown countdown is only painted while the Heat tab is showing.
  if (tab !== "nextheat") stopCooldownTicker();
  // Auto-refresh when switching tabs
  if (tab === "scoreboard") startBoardPolling();
  else stopBoardPolling();
  if (tab === "matches") loadMatches();
  if (tab === "teams") {
    loadTeamsAndPlayers();
    setTeamsTabView(highlightedPlayer ? "teams" : "players");
  }
  if (tab === "nextheat" || tab === "admin") {
    startHeatPolling();
    // Populate matches cache so matchup tile expansion can compute cup stats
    // without waiting for a tab switch.
    loadMatches();
  } else {
    stopHeatPolling();
  }
  if (tab === "admin") {
    loadAdminHeatInfo();
    if (adminToken) loadAdminPlayers();
  }
  if (tab === "register") {
    // Refresh the roster cache so dropdowns reflect any CSV uploads, new
    // teams, or deletions that happened since the last visit.
    loadTeamsAndPlayers();
    loadCurrentHeat();
    // Reset cups hit dropdowns to 0
    document.getElementById("team1_score").value = "0";
    document.getElementById("team2_score").value = "0";
    startRegisterPolling();
  } else {
    stopRegisterPolling();
  }
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => activateTab(btn.dataset.tab));
});

function startRegisterPolling() {
  // Keep the Register Score tab's dropdowns + matchup cache in sync with the
  // server. If another device advances the heat while this tab is open, we'd
  // otherwise let the user submit a stale pair; the backend now also
  // rejects that, but syncing the UI gives the clearer error.
  stopRegisterPolling();
  registerPollInterval = setInterval(loadCurrentHeat, 3000);
}

function stopRegisterPolling() {
  if (registerPollInterval) {
    clearInterval(registerPollInterval);
    registerPollInterval = null;
  }
}

// Error banner helper
function showError(msg) {
  const banner = document.getElementById("error-banner");
  banner.textContent = msg;
  banner.classList.remove("hidden");
  // Error banner lives on top of the DOM and is not re-rendered by the 1s
  // board-polling cycle, so its visibility is purely driven by this timeout.
  // 12s keeps it readable on mobile without lingering indefinitely.
  setTimeout(() => banner.classList.add("hidden"), 12000);
}

function showSuccess() {
  const el = document.getElementById("success-msg");
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 3000);
}

// ── Leaderboard ──────────────────────────────────────────────────────

async function loadLeaderboard() {
  // Shuffled mode ranks players. The team leaderboard would list ephemeral
  // "A & B" pairs as teams, so it is never even fetched there; and while the
  // mode is still unknown we do not guess.
  if (isShuffledMode()) return loadPlayerLeaderboard();
  if (document.body.dataset.mode !== MODE_FIXED) return;
  try {
    const resp = await fetch(API_BASE_URL + "/leaderboard");
    if (!resp.ok) throw new Error("Failed to load leaderboard");
    const data = await resp.json();
    renderLeaderboard(data);
  } catch (err) {
    showError("Could not load leaderboard: " + err.message);
  }
}

function renderLeaderboard(entries) {
  const tbody = document.getElementById("leaderboard-body");
  if (entries.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-msg">No matches yet</td></tr>';
    return;
  }
  // Sort by total score descending
  entries.sort((a, b) => b.total_score - a.total_score);
  const medals = ["\u{1F947}", "\u{1F948}", "\u{1F949}"]; // gold, silver, bronze
  tbody.innerHTML = entries
    .map(
      (e, i) => `
    <tr>
      <td>${i < 3 ? medals[i] : (i + 1) + "."}</td>
      <td>${escapeHtml(e.team_name)}</td>
      <td>${e.total_score}</td>
      <td>${e.total_wins}</td>
      <td>${e.total_loss}</td>
      <td>${e.total_matches}</td>
    </tr>`
    )
    .join("");
  applyTeamHighlight();
}

// Escapes quotes as well as <, > and &, so the result is safe both as element
// text and inside a double- or single-quoted attribute value.
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

function escapeHtml(text) {
  if (text === null || text === undefined) return "";
  return String(text).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}

// ── Score Animation ──────────────────────────────────────────────────

// `isPerPlayer` (shuffled): the "+1 / -1" merges into each player's points for
// this game; there is no team total to count up to, so the animation ends there.
async function showScoreAnimation(t1Name, t1Cups, t2Name, t2Cups, { isPerPlayer = false } = {}) {
  const overlay = document.getElementById("score-animation-overlay");
  const delay = (ms) => new Promise(r => setTimeout(r, ms));

  // Motion-sensitive users skip the ~8s overlay: confirm and go to the board.
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    showSuccess();
    document.querySelector('[data-tab="scoreboard"]').click();
    return;
  }

  let t1Adj = 0, t2Adj = 0;
  if (t1Cups > t2Cups) { t1Adj = 1; t2Adj = -1; }
  else if (t2Cups > t1Cups) { t2Adj = 1; t1Adj = -1; }

  const t1MatchScore = t1Cups + t1Adj;
  const t2MatchScore = t2Cups + t2Adj;

  // Fetch current leaderboard to get total scores (already includes this match)
  let t1Total = 0, t2Total = 0;
  try {
    const resp = isPerPlayer ? null : await fetch(API_BASE_URL + "/leaderboard");
    if (resp && resp.ok) {
      const board = await resp.json();
      for (const e of board) {
        if (e.team_name === t1Name) t1Total = e.total_score;
        if (e.team_name === t2Name) t2Total = e.total_score;
      }
    }
  } catch (_) { /* ignore */ }

  const t1PrevTotal = t1Total - t1MatchScore;
  const t2PrevTotal = t2Total - t2MatchScore;

  function adjLabel(adj) {
    if (adj > 0) return "+1";
    if (adj < 0) return "-1";
    return "\u00B10";
  }

  // ── Reset everything to clean state ──
  const animClasses = [
    "phase-in", "slide-up", "merge-up", "merge-down",
    "bounce", "fade-out", "slam-in", "win", "loss", "tie"
  ];
  overlay.querySelectorAll("*").forEach(el => {
    animClasses.forEach(c => el.classList.remove(c));
    el.style.color = "";
  });

  // Set content
  const el = (id) => document.getElementById(id);
  el("anim-team1-name").textContent = t1Name;
  el("anim-team1-name").className = "score-anim-name";
  el("anim-team1-cups").textContent = t1Cups;
  el("anim-team1-cups").className = "score-anim-cups";
  el("anim-team1-cups-label").textContent = "cups hit";
  el("anim-team1-cups-label").className = "score-anim-cups-label";
  el("anim-team1-adj").textContent = adjLabel(t1Adj);
  el("anim-team1-adj").className = "score-anim-adj" + (t1Adj > 0 ? " win" : t1Adj < 0 ? " loss" : " tie");
  el("anim-team1-total").textContent = t1PrevTotal;
  el("anim-team1-total").className = "score-anim-total";
  el("anim-team1-total-label").textContent = "total score";
  el("anim-team1-total-label").className = "score-anim-total-label";

  el("anim-team2-name").textContent = t2Name;
  el("anim-team2-name").className = "score-anim-name";
  el("anim-team2-cups").textContent = t2Cups;
  el("anim-team2-cups").className = "score-anim-cups";
  el("anim-team2-cups-label").textContent = "cups hit";
  el("anim-team2-cups-label").className = "score-anim-cups-label";
  el("anim-team2-adj").textContent = adjLabel(t2Adj);
  el("anim-team2-adj").className = "score-anim-adj" + (t2Adj > 0 ? " win" : t2Adj < 0 ? " loss" : " tie");
  el("anim-team2-total").textContent = t2PrevTotal;
  el("anim-team2-total").className = "score-anim-total";
  el("anim-team2-total-label").textContent = "total score";
  el("anim-team2-total-label").className = "score-anim-total-label";

  overlay.querySelector(".score-anim-vs").className = "score-anim-vs";

  // Show overlay and force reflow to reset CSS animations
  overlay.classList.remove("hidden", "fade-out");
  void overlay.offsetHeight;

  // Helper shorthand
  const $ = (sel) => overlay.querySelector(sel);
  const $$ = (sel) => overlay.querySelectorAll(sel);

  // ── Phase 1: Names + VS pop in ──
  $$(".score-anim-name").forEach(e => e.classList.add("phase-in"));
  $(".score-anim-vs").classList.add("phase-in");
  await delay(400);

  // ── Phase 2: Cup scores pop in ──
  $$(".score-anim-cups").forEach(e => e.classList.add("phase-in"));
  $$(".score-anim-cups-label").forEach(e => e.classList.add("phase-in"));
  await delay(1000);

  // ── Phase 3: +1/-1 slide up from bottom ──
  $$(".score-anim-adj").forEach(e => e.classList.add("slide-up"));
  await delay(1200);

  // ── Phase 4: +1/-1 merge UP into cups, cups bounce + update ──
  $$(".score-anim-adj").forEach(e => {
    e.classList.remove("slide-up");
    void e.offsetHeight;
    e.classList.add("merge-up");
  });
  await delay(250);
  const cups1 = el("anim-team1-cups");
  const cups2 = el("anim-team2-cups");
  cups1.textContent = t1MatchScore;
  cups2.textContent = t2MatchScore;
  cups1.className = "score-anim-cups bounce";
  cups2.className = "score-anim-cups bounce";
  $$(".score-anim-cups-label").forEach(e => e.textContent = isPerPlayer ? "points each" : "match score");
  await delay(1200);

  if (isPerPlayer) {
    await delay(800);
    overlay.classList.add("fade-out");
    await delay(600);
    overlay.classList.add("hidden");
    overlay.classList.remove("fade-out");
    document.querySelector('[data-tab="scoreboard"]').click();
    return;
  }

  // ── Phase 5: Previous total slides up from bottom ──
  $$(".score-anim-total").forEach(e => e.classList.add("slide-up"));
  $$(".score-anim-total-label").forEach(e => e.classList.add("slide-up"));
  await delay(1200);

  // ── Phase 6: Cups merge DOWN into total, total bounces + updates ──
  cups1.className = "score-anim-cups merge-down";
  cups2.className = "score-anim-cups merge-down";
  $$(".score-anim-cups-label").forEach(e => {
    e.className = "score-anim-cups-label fade-out";
  });
  await delay(300);
  const total1 = el("anim-team1-total");
  const total2 = el("anim-team2-total");
  total1.textContent = t1Total;
  total2.textContent = t2Total;
  total1.className = "score-anim-total bounce";
  total2.className = "score-anim-total bounce";
  total1.style.color = "var(--text)";
  total2.style.color = "var(--text)";
  await delay(2000);

  // ── Fade out ──
  overlay.classList.add("fade-out");
  await delay(600);
  overlay.classList.add("hidden");
  overlay.classList.remove("fade-out");
  document.querySelector('[data-tab="scoreboard"]').click();
}

// ── Register match ───────────────────────────────────────────────────

document.getElementById("match-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target;
  if (isShuffledMode()) {
    await submitShuffledMatch(form);
    return;
  }
  const body = {
    team1_name: form.team1_name.value.trim(),
    team2_name: form.team2_name.value.trim(),
    team1_score: parseInt(form.team1_score.value, 10),
    team2_score: parseInt(form.team2_score.value, 10),
    heat: parseInt(form.heat.value, 10) || 1,
  };

  if (!body.team1_name || !body.team2_name) {
    showError("Both team names are required");
    return;
  }
  if (body.team1_score < 0 || body.team2_score < 0 || body.team1_score > 6 || body.team2_score > 6) {
    showError("Scores must be between 0 and 6");
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/matches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    form.reset();
    showScoreAnimation(body.team1_name, body.team1_score, body.team2_name, body.team2_score);
  } catch (err) {
    showError("Failed to submit: " + err.message);
  }
});


// ── Matches ──────────────────────────────────────────────────────────

async function loadMatches() {
  try {
    const resp = await fetch(API_BASE_URL + "/matches");
    if (!resp.ok) throw new Error("Failed to load matches");
    const data = await resp.json();
    matchesCache = data;
    renderMatches(data);
  } catch (err) {
    showError("Could not load matches: " + err.message);
  }
}

function renderMatches(matches) {
  // Shuffled rows resolve their players from ids: make sure the names are loaded.
  if (isShuffledMode()) ensurePlayerStats();
  const tbody = document.getElementById("matches-body");
  if (matches.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty-msg">No matches yet</td></tr>';
    return;
  }
  tbody.innerHTML = matches
    .map(
      (m) => `
    <tr>
      <td>${historyTeamHtml(m.team1_name, m.team1_player_ids)}</td>
      <td class="score-cell">${m.team1_score} - ${m.team2_score}</td>
      <td>${historyTeamHtml(m.team2_name, m.team2_player_ids)}</td>
      <td class="score-cell">${m.phase === "semifinals" ? "SF" : m.phase === "finals" ? "F" : m.heat}${
        Number.isInteger(m.table) ? `<span class="cell-sub">Table ${m.table}</span>` : ""
      }</td>
      <td class="date-cell">${formatDate(m.created_at)}</td>
      <td><button class="btn-delete" onclick="deleteMatch('${m.id}')">✕</button></td>
    </tr>`
    )
    .join("");
  applyTeamHighlight();
}

function formatDate(iso) {
  try {
    const d = new Date(iso);
    return d.toLocaleDateString() + " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch {
    return iso;
  }
}

async function deleteMatch(matchId) {
  const pin = prompt("Enter admin PIN to delete this match:");
  if (!pin) return;

  try {
    const resp = await fetch(API_BASE_URL + "/matches/" + matchId, {
      method: "DELETE",
      headers: { "X-Admin-Token": pin },
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    loadMatches();
    // Also refresh leaderboard since it depends on matches
    loadLeaderboard();
    // And refresh heat info so Heat Management button states (Setup Next
    // Heat, Start Knockout, Wrap-up) reflect the new teams_not_recorded /
    // leaderboard totals.
    loadHeatInfo();
  } catch (err) {
    showError("Failed to delete match: " + err.message);
  }
}


// ── Teams + Players ──────────────────────────────────────────────────

async function loadTeamsAndPlayers() {
  try {
    const [teamsResp, playersResp] = await Promise.all([
      fetch(API_BASE_URL + "/teams"),
      fetch(API_BASE_URL + "/players"),
    ]);
    if (!teamsResp.ok) throw new Error("Failed to load teams");
    if (!playersResp.ok) throw new Error("Failed to load players");
    const [teams, players] = await Promise.all([teamsResp.json(), playersResp.json()]);
    teamsCache = teams;
    playersCache = players;
    renderTeams(teams, players);
    renderRegisteredPlayers(players, teams);
    populateTeamDropdowns();
  } catch (err) {
    showError("Could not load roster: " + err.message);
  }
}

function _playerNameById(players, playerId) {
  const hit = players.find(p => p.id === playerId);
  return hit ? hit.name : "";
}

function _teamNameByPlayerId(teams, playerTeamId) {
  if (!playerTeamId) return "";
  const hit = teams.find(t => t.id === playerTeamId);
  return hit ? hit.name : "";
}

function renderTeams(teams, players) {
  const tbody = document.getElementById("teams-body");
  // Public Teams tab hides 0-member teams entirely — admin-only per spec.
  const visible = (teams || []).filter(t => (t.member_ids || []).length > 0);
  if (visible.length === 0) {
    tbody.innerHTML = '<tr><td colspan="3" class="empty-msg">No teams registered yet</td></tr>';
    return;
  }
  tbody.innerHTML = visible
    .map(
      (t, i) => {
        const memberNames = (t.member_ids || [])
          .map(pid => _playerNameById(players || [], pid))
          .filter(n => n.length > 0)
          .sort((a, b) => a.localeCompare(b));
        const memberSpans = memberNames
          .map(name => `<span class="team-member-name" data-player="${escapeHtml(name)}">${escapeHtml(name)}</span>`)
          .join("<br>");
        return `
    <tr>
      <td>${i + 1}</td>
      <td class="team-name-cell" data-team="${escapeHtml(t.name)}">${escapeHtml(t.name)}</td>
      <td>${memberSpans}</td>
    </tr>`;
      }
    )
    .join("");
  applyTeamHighlight();
}

function renderRegisteredPlayers(players, teams) {
  const tbody = document.getElementById("players-body");
  const safePlayers = (players || []).slice();
  if (safePlayers.length === 0) {
    tbody.innerHTML = '<tr><td colspan="5" class="empty-msg">No players registered yet</td></tr>';
    return;
  }
  // Sort by name using the default locale — handles Danish Æ/Ø/Å correctly.
  safePlayers.sort((a, b) => a.name.localeCompare(b.name));
  tbody.innerHTML = safePlayers
    .map(
      (p, i) => {
        const teamName = _teamNameByPlayerId(teams || [], p.team_id);
        // Treat both "no team_id" and "team_id points at a missing team" as unassigned.
        const unassigned = !p.team_id || !teamName;
        // Inactive state matters in shuffled mode only; "unassigned" in fixed mode
        // only. The CSS keys the dimming off body[data-mode], so a mode flip needs
        // no re-render.
        const isActive = p.active !== false;
        const rowClasses = [unassigned ? "player-unassigned" : "", isActive ? "" : "player-inactive"]
          .filter(Boolean)
          .join(" ");
        const rowCls = rowClasses ? ` class="${rowClasses}"` : '';
        const statusCell = `<td class="player-status-cell shuffled-only"><span class="status-pill ${isActive ? "is-active" : "is-inactive"}">${isActive ? "In rotation" : "Inactive"}</span></td>`;
        const checked = highlightedPlayer === p.name ? "checked" : "";
        const teamCell = unassigned
          ? '<td class="player-team-cell fixed-only muted">Unassigned</td>'
          : `<td class="player-team-cell fixed-only" data-team="${escapeHtml(teamName)}">${escapeHtml(teamName)}</td>`;
        return `
    <tr${rowCls}>
      <td>${i + 1}</td>
      <td class="player-name-cell" data-player="${escapeHtml(p.name)}">${escapeHtml(p.name)}</td>
      ${teamCell}
      ${statusCell}
      <td><input type="checkbox" class="player-check" aria-label="This is me: ${escapeHtml(p.name)}" data-player="${escapeHtml(p.name)}" data-team="${escapeHtml(teamName)}" ${checked} /></td>
    </tr>`;
      }
    )
    .join("");
  applyTeamHighlight();
}

function populateTeamDropdowns() {
  // Dropdowns must mirror the current heat's schedule so the user can't pick
  // a sitting-out team. Source of truth: the teams referenced in
  // ``currentMatchups``. Fall back to the legacy roster-minus-sitting rule
  // only when the heat has no scheduled matchups yet (fresh roster upload).
  const sittingSet = new Set(currentSittingOut || []);
  const playingSet = new Set(
    (currentMatchups || []).flatMap((m) => [m.team1_name, m.team2_name]),
  );
  let names;
  if (playingSet.size > 0) {
    names = [...playingSet].sort((a, b) => a.localeCompare(b));
  } else {
    names = (teamsCache || [])
      .filter((t) => (t.member_ids || []).length > 0)
      .map((t) => t.name)
      .filter((name) => !sittingSet.has(name))
      .sort((a, b) => a.localeCompare(b));
  }
  if (knockoutActiveTeams && knockoutActiveTeams.length > 0) {
    const allowed = new Set(knockoutActiveTeams);
    names = names.filter((n) => allowed.has(n));
  }
  const selects = [document.getElementById("team1_name"), document.getElementById("team2_name")];
  selects.forEach((sel) => {
    const current = sel.value;
    sel.innerHTML = '<option value="" disabled selected>Select a team</option>';
    names.forEach((name) => {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      sel.appendChild(opt);
    });
    // Restore previous selection if still valid
    if (current && names.includes(current)) sel.value = current;
  });
  // Auto-select highlighted team as Team 1 and trigger opponent auto-fill
  const team1Sel = document.getElementById("team1_name");
  if (highlightedTeam && names.includes(highlightedTeam)) {
    team1Sel.value = highlightedTeam;
    team1Sel.dispatchEvent(new Event("change"));
  }
}


// Auto-select opponent when a team is selected in Register Score. Prefer
// unrecorded matchups so picking a team from an unplayed pair doesn't get
// shadowed by a sibling matchup that's already been scored (knockout SF).
function _findOpponent(selected) {
  const sorted = [...currentMatchups].sort((a, b) => (a.recorded ? 1 : 0) - (b.recorded ? 1 : 0));
  for (const m of sorted) {
    if (m.team1_name === selected) return m.team2_name;
    if (m.team2_name === selected) return m.team1_name;
  }
  return null;
}

document.getElementById("team1_name").addEventListener("change", () => {
  const selected = document.getElementById("team1_name").value;
  if (!selected || currentMatchups.length === 0) return;
  const opp = _findOpponent(selected);
  if (opp) document.getElementById("team2_name").value = opp;
});

document.getElementById("team2_name").addEventListener("change", () => {
  const selected = document.getElementById("team2_name").value;
  if (!selected || currentMatchups.length === 0) return;
  const opp = _findOpponent(selected);
  if (opp) document.getElementById("team1_name").value = opp;
});


// ── Heat ─────────────────────────────────────────────────────────────────

// Heat responses can overtake each other (a slow poll answering after a vote that
// was sent later). Every request takes a number when it is sent; a response is only
// rendered if nothing sent later has been rendered already.
let heatRequestCounter = 0;
let heatRenderedRequest = 0;

function nextHeatRequestId() {
  heatRequestCounter += 1;
  return heatRequestCounter;
}

function applyHeatInfoIfNewest(requestId, heatInfo) {
  if (requestId < heatRenderedRequest) return false;
  heatRenderedRequest = requestId;
  renderHeatInfo(heatInfo);
  return true;
}

// For the response of a POST (vote, admin action, mode switch). It is numbered when it
// arrives, so it is newer than every poll that was sent before it and still loses to
// nothing; a poll that was in flight and lands afterwards is dropped instead of briefly
// rendering older state over it.
function applyHeatInfoFromAction(heatInfo) {
  return applyHeatInfoIfNewest(nextHeatRequestId(), heatInfo);
}

async function loadHeatInfo() {
  const requestId = nextHeatRequestId();
  try {
    const resp = await fetch(API_BASE_URL + "/heat");
    if (!resp.ok) throw new Error("Failed to load heat info");
    noteServerDateHeader(resp);
    const data = await resp.json();

    applyHeatInfoIfNewest(requestId, data);
  } catch (err) {
    showNeutralLabels();
    showError("Could not load heat info: " + err.message);
  }
}

function startHeatPolling() {
  loadHeatInfo();
  if (!isShuffledMode()) loadMatches();
  stopHeatPolling();
  let tick = 0;
  heatPollInterval = setInterval(() => {
    tick += 1;
    loadHeatInfo();
    if (isShuffledMode()) {
      // Tile stats come from the player leaderboard, which changes only when a
      // score lands: a slower refresh is plenty, and only while the tiles show.
      refreshStatsOnPollTick(tick);
      return;
    }
    // Refresh matches cache each tick so _teamCupStats has real numbers —
    // otherwise the matchup-card expansion renders 0.0 until the user
    // visits the Matches tab.
    loadMatches();
  }, 1000);
}

function stopHeatPolling() {
  if (heatPollInterval) { clearInterval(heatPollInterval); heatPollInterval = null; }
}

function startBoardPolling() {
  loadLeaderboard();
  stopBoardPolling();
  boardPollInterval = setInterval(loadLeaderboard, 1000);
}

function stopBoardPolling() {
  if (boardPollInterval) { clearInterval(boardPollInterval); boardPollInterval = null; }
}

function renderHeatInfo(heatInfo) {
  lastTimerStartedAt = heatInfo.timer_started_at || null;
  noteHeatForClock(heatInfo);
  syncMode(heatInfo);
  updateReshuffleState(heatInfo);

  // Cache matchups for auto-select in Register Score
  currentMatchups = heatInfo.matchups || [];
  currentSittingOut = heatInfo.teams_sitting_out || [];

  // Phase-aware heat-number display: SF / F / numeric.
  const phase = heatInfo.phase || "regular";
  const heatNumEl = document.getElementById("heat-number");
  if (phase === "semifinals") {
    heatNumEl.textContent = "SF";
  } else if (phase === "finals" || phase === "complete") {
    heatNumEl.textContent = "F";
  } else {
    heatNumEl.textContent = heatInfo.current_heat;
  }

  // Matchups heading text + glow class — silver for Semi Finals, gold for
  // Finals. Both get the same size bump via the shared CSS rule.
  const headingEl = document.getElementById("heat-matchups-heading");
  if (headingEl) {
    headingEl.classList.remove("heading-finals", "heading-semis");
    if (phase === "semifinals") {
      headingEl.textContent = "Semi Finals";
      headingEl.classList.add("heading-semis");
    } else if (phase === "finals" || phase === "complete") {
      headingEl.textContent = "Finals";
      headingEl.classList.add("heading-finals");
    } else {
      headingEl.textContent = "Matchups";
    }
  }

  // Winner banner — visible once the Finals match is recorded.
  const bannerEl = document.getElementById("winner-banner");
  if (bannerEl) {
    const finalsRecorded =
      (phase === "complete" || (phase === "finals" && (heatInfo.matchups || []).some((m) => m.recorded))) &&
      (heatInfo.matchups || []).length === 1 &&
      heatInfo.matchups[0].recorded &&
      heatInfo.matchups[0].winner;
    // Shuffled knockout is 1v1: the server names the single champion.
    const shuffledChampion = isKnockoutPhase(heatInfo) ? championText(heatInfo) : null;
    // A persistent role="status" region: only its text changes, so it is announced
    // once when the champion appears (and not again on every poll).
    if (shuffledChampion) {
      setTextIfChanged(bannerEl, shuffledChampion);
    } else if (finalsRecorded && !isKnockoutPhase(heatInfo)) {
      setTextIfChanged(bannerEl, `🏆 Champions: ${heatInfo.matchups[0].winner}`);
    } else {
      setTextIfChanged(bannerEl, "");
    }
  }

  // Maintain the knockout roster used to filter Register-Score dropdowns.
  // SF: all four seeds. F: the two finalists from the stored matchup.
  // Complete / Regular: clear the filter.
  const prevKnockoutActive = knockoutActiveTeams.join("|");
  if (phase === "semifinals") {
    knockoutActiveTeams = Array.isArray(heatInfo.knockout_seeds)
      ? [...heatInfo.knockout_seeds]
      : [];
  } else if (phase === "finals") {
    const m = (heatInfo.matchups || [])[0];
    knockoutActiveTeams = m ? [m.team1_name, m.team2_name] : [];
  } else {
    knockoutActiveTeams = [];
  }
  if (prevKnockoutActive !== knockoutActiveTeams.join("|")) {
    populateTeamDropdowns();
  }

  // Hide Wrap-up / Start-Knockout controls outside the regular phase.
  const lastHeatLabel = document.querySelector('label.admin-checkbox:has(#last-heat-checkbox)');
  const lastHeatCheckbox = document.getElementById("last-heat-checkbox");
  const knockoutBtn = document.getElementById("start-knockout-btn");
  const knockoutWrap = knockoutBtn ? knockoutBtn.closest(".admin-knockout-wrap") : null;
  if (lastHeatLabel) lastHeatLabel.classList.toggle("hidden", phase !== "regular");
  if (knockoutWrap) knockoutWrap.classList.toggle("hidden", phase !== "regular");
  // Feasibility gates (server-computed). Disable the checkbox + button when
  // the action wouldn't leave all teams with equal match counts.
  if (lastHeatCheckbox) {
    const allowed = !!heatInfo.wrap_up_allowed;
    if (!allowed) lastHeatCheckbox.checked = false;
    lastHeatCheckbox.disabled = !allowed;
    if (lastHeatLabel) lastHeatLabel.classList.toggle("admin-checkbox-disabled", !allowed);
  }
  if (knockoutBtn) {
    knockoutBtn.disabled = !heatInfo.knockout_allowed;
  }
  // "Setup Next Heat" requires every playing team in the current heat to have
  // registered its score. Disable when any team is still outstanding.
  const setupNextBtn = document.getElementById("start-next-heat-btn");
  if (setupNextBtn) {
    const notRecorded = heatInfo.teams_not_recorded || [];
    const outsideRegular = phase !== "regular" && phase !== "semifinals";
    setupNextBtn.disabled = notRecorded.length > 0 || outsideRegular;
  }

  // Update timer display. Once every table is scored (Shuffled cooldown) the heat is
  // over: drop the "Time remaining" clock (no ticking, no buzzer) so it never runs
  // beside "Next heat in mm:ss".
  const isCooldown = heatInfo.mode === MODE_SHUFFLED && !!heatInfo.cooldown_ends_at;
  updateTimerDisplay(isCooldown ? null : heatInfo.timer_started_at, heatInfo.timer_duration);

  // Update rules page heat-minutes placeholder (only when the server told us)
  const rulesMinutesEl = document.getElementById("rules-heat-minutes");
  const heatMinutes = secondsToMinutes(heatInfo.timer_duration);
  if (rulesMinutesEl && heatMinutes !== null) {
    rulesMinutesEl.textContent = heatMinutes;
  }

  if (heatInfo.mode === MODE_SHUFFLED) {
    renderShuffledHeat(heatInfo);
  } else {
    renderFixedHeat(heatInfo);
  }
  renderNextHeat(heatInfo);
  renderCooldown(heatInfo);
  renderVotePanel(heatInfo);
  renderKnockoutHints(heatInfo);

  applyTeamHighlight();
}

function renderFixedHeat(heatInfo) {
  const container = document.getElementById("heat-matchups");

  if (!heatInfo.matchups || heatInfo.matchups.length === 0) {
    commitHeatHtml(container, '<p class="empty-msg">No matchups available – register more teams</p>');
    return;
  }

  const cardsHtml = heatInfo.matchups
    .map(
      (m, idx) => {
        // Underdog (team2, lower pts) goes on the left as Red (starts first)
        // Favorite (team1, higher pts) goes on the right as Blue
        const redName = m.team2_name;
        const blueName = m.team1_name;
        const redScore = m.team2_score;
        const blueScore = m.team1_score;

        // Display updated points if match is recorded (original + cups + win/loss bonus)
        let redPts = m.team2_points;
        let bluePts = m.team1_points;
        if (m.recorded && redScore != null && blueScore != null) {
          const redBonus = redScore > blueScore ? 1 : redScore < blueScore ? -1 : 0;
          const blueBonus = blueScore > redScore ? 1 : blueScore < redScore ? -1 : 0;
          redPts += redScore + redBonus;
          bluePts += blueScore + blueBonus;
        }

        const redWinner = m.winner === redName;
        const blueWinner = m.winner === blueName;
        const winnerClass = redWinner ? 'winner-left' : blueWinner ? 'winner-right' : '';
        const recordedClass = m.recorded ? 'matchup-recorded' : 'matchup-pending';
        const scoreText = m.recorded
          ? `<span class="matchup-score">${redScore} \u2013 ${blueScore}</span>`
          : '<span class="matchup-score pending">Not recorded</span>';
        const tableNumber = idx + 1;

        const redStats = _teamCupStats(redName);
        const blueStats = _teamCupStats(blueName);
        const fmt = (v) => v.toFixed(1);
        const renderStats = (s) => `
          <div>Avg Cups: ${fmt(s.avg)}</div>
          <div>Stdev Cups: ${fmt(s.stdev)}</div>
          <div>Min Cups: ${s.min}</div>
          <div>Max Cups: ${s.max}</div>`;
        const matchupKey = _matchupKey(redName, blueName);
        const renderMembers = (teamName) => {
          const team = (teamsCache || []).find(t => t.name === teamName);
          if (!team || !team.member_ids || team.member_ids.length === 0) return "";
          const names = team.member_ids
            .map(pid => _playerNameById(playersCache || [], pid))
            .filter(n => n.length > 0)
            .sort((a, b) => a.localeCompare(b));
          if (names.length === 0) return "";
          return names.map(n => `<div>${escapeHtml(n)}</div>`).join("");
        };
        const redMembers = renderMembers(redName);
        const blueMembers = renderMembers(blueName);
        return `
    <div class="matchup-card ${recordedClass} ${winnerClass}" data-expanded="false" data-matchup-key="${escapeHtml(matchupKey)}">
      <button type="button" class="matchup-toggle" aria-expanded="false" aria-controls="${panelId("fixed", idx)}" data-matchup-key="${escapeHtml(matchupKey)}">
        <span class="matchup-team red-side">
          <span class="matchup-name-row"><span class="matchup-name">${escapeHtml(redName)}</span></span>
          <span class="matchup-pts">${redPts} pts</span>
        </span>
        <span class="matchup-center">
          <span class="matchup-table">Table ${tableNumber}</span>
          <span class="matchup-vs">VS</span>
          ${scoreText}
        </span>
        <span class="matchup-team blue-side">
          <span class="matchup-name-row"><span class="matchup-name">${escapeHtml(blueName)}</span></span>
          <span class="matchup-pts">${bluePts} pts</span>
        </span>
      </button>
      <div class="matchup-panel fixed-panel" id="${panelId("fixed", idx)}">
        <div class="matchup-team-detail">
          <div class="matchup-members">${redMembers}</div>
          <div class="matchup-team-stats">${renderStats(redStats)}</div>
        </div>
        <div class="matchup-team-detail">
          <div class="matchup-members">${blueMembers}</div>
          <div class="matchup-team-stats">${renderStats(blueStats)}</div>
        </div>
      </div>
    </div>`;
      }
    )
    .join("");

  // Summary line
  const total = heatInfo.teams_recorded.length + heatInfo.teams_not_recorded.length;
  const recorded = heatInfo.teams_recorded.length;
  commitHeatHtml(container, cardsHtml + `
    <div class="heat-summary">
      <span>${recorded} / ${total} teams recorded</span>
    </div>`);

  // Sitting-out section
  const sittingSection = document.getElementById("heat-sitting-out");
  const sittingList = document.getElementById("heat-sitting-out-list");
  const sitting = heatInfo.teams_sitting_out || [];
  if (sittingSection && sittingList) {
    if (sitting.length === 0) {
      sittingSection.classList.add("hidden");
      setHtmlIfChanged(sittingList, "");
    } else {
      sittingSection.classList.remove("hidden");
      setHtmlIfChanged(
        sittingList,
        sitting
          .map((name) => `<li data-team="${escapeHtml(name)}">${escapeHtml(name)}</li>`)
          .join(""),
      );
    }
  }
}

let _lastHeatSignature = "";
let _lastMaxCups = 0;

function _syncScoreDropdowns(maxCups) {
  if (maxCups === _lastMaxCups) return;
  _lastMaxCups = maxCups;
  ["team1_score", "team2_score"].forEach((id) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = "";
    for (let i = 0; i <= maxCups; i += 1) {
      const opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = String(i);
      sel.appendChild(opt);
    }
    // Preserve prior selection if still valid, else default to 0.
    sel.value = prev && Number(prev) <= maxCups ? prev : "0";
  });
}

async function loadCurrentHeat() {
  try {
    const resp = await fetch(API_BASE_URL + "/heat");
    if (!resp.ok) throw new Error("Failed to load heat");
    const data = await resp.json();
    syncMode(data);
    document.getElementById("heat").value = data.current_heat;
    currentSittingOut = data.teams_sitting_out || [];
    currentMatchups = data.matchups || [];
    if (Number.isInteger(data.max_cups) && data.max_cups > 0) {
      _syncScoreDropdowns(data.max_cups);
    }
    if (data.mode === MODE_SHUFFLED) {
      syncRegisterShuffled(data);
      return;
    }
    const phase = data.phase || "regular";
    if (phase === "semifinals") {
      knockoutActiveTeams = Array.isArray(data.knockout_seeds)
        ? [...data.knockout_seeds]
        : [];
    } else if (phase === "finals") {
      const m = (data.matchups || [])[0];
      knockoutActiveTeams = m ? [m.team1_name, m.team2_name] : [];
    } else {
      knockoutActiveTeams = [];
    }
    // Only rebuild dropdowns when the relevant state actually changes, so a
    // 3-second poll doesn't clobber the user's in-progress selections.
    const signature = [
      data.current_heat,
      phase,
      currentSittingOut.join(","),
      knockoutActiveTeams.join(","),
      currentMatchups.map((m) => m.team1_name + "|" + m.team2_name).join("~"),
    ].join("#");
    if (signature !== _lastHeatSignature) {
      _lastHeatSignature = signature;
      populateTeamDropdowns();
    }
  } catch (err) {
    // Fall back to heat 1 for the locked field; the server still decides the
    // real heat on submit. Say why in the console instead of failing silently.
    console.warn("Could not load the current heat:", err);
    showNeutralLabels();
    document.getElementById("heat").value = 1;
  }
}

document.getElementById("start-next-heat-btn").addEventListener("click", async () => {
  const lastHeatCheckbox = document.getElementById("last-heat-checkbox");
  // The wrap-up checkbox is hidden in shuffled mode; never send a stale value.
  const lastHeat = !isShuffledMode() && !!(lastHeatCheckbox && lastHeatCheckbox.checked);
  const promptMsg = lastHeat
    ? "Setup the next heat in Wrap-up mode — only teams with the fewest games play. Continue?"
    : "This will setup the next heat (advance heat number and generate new matchups). Continue?";
  if (!confirm(promptMsg)) return;

  try {
    const resp = await fetch(API_BASE_URL + "/heat/start-next", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ last_heat: lastHeat }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    const data = await resp.json();
    applyHeatInfoFromAction(data);
    updateAdminHeat(data.current_heat);
    // Wrap-up checkbox stays in its current state — user explicitly decides
    // when to flip it off. renderHeatInfo will auto-uncheck it once the
    // server reports wrap_up_allowed=false.
  } catch (err) {
    if (isStateChangedMessage(err.message)) {
      reloadAfterStateChange("Could not setup next heat");
      return;
    }
    showError("Could not setup next heat: " + err.message);
  }
});

document.getElementById("start-heat-timer-btn").addEventListener("click", async () => {
  if (!confirm("Start the heat timer? The countdown will be visible to all players.")) return;

  // Unlock audio context within user gesture
  getAudioCtx();

  try {
    const resp = await fetchRetryOnBusy(API_BASE_URL + "/heat/start-timer", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    const data = await resp.json();
    applyHeatInfoFromAction(data);
    updateAdminHeat(data.current_heat);
  } catch (err) {
    showError("Could not start heat timer: " + err.message);
  }
});

document.getElementById("set-heat-btn").addEventListener("click", async () => {
  const heatStr = prompt("Enter the heat number to set:");
  if (!heatStr) return;
  const heatNum = parseInt(heatStr, 10);
  if (isNaN(heatNum) || heatNum < 1) {
    showError("Heat must be a positive number");
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/heat/set", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ heat: heatNum }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    const data = await resp.json();
    applyHeatInfoFromAction(data);
    updateAdminHeat(data.current_heat);
  } catch (err) {
    showError("Could not set heat: " + err.message);
  }
});


// Start Knockout — triggers the top-4 bracket once admin is ready.
const startKnockoutBtn = document.getElementById("start-knockout-btn");
if (startKnockoutBtn) {
  startKnockoutBtn.addEventListener("click", async () => {
    const isShuffled = isShuffledMode();
    const question = isShuffled
      ? "Start the 1v1 knockout? The top 4 players by APPG go to the semi-finals."
      : "Start Knockout? The top 4 teams advance to the semi-finals.";
    // The warning is informational (it never blocks), but the admin should see it here.
    const warning = isShuffled ? flowEl("knockout-warning").textContent : "";
    if (!confirm(warning ? `${question}\n\n${warning}` : question)) return;
    try {
      const resp = await fetch(API_BASE_URL + "/admin/start-knockout", {
        method: "POST",
        headers: { "X-Admin-Token": adminToken },
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        throw new Error(detail.detail || "Server error " + resp.status);
      }
      const data = await resp.json();
      applyHeatInfoFromAction(data);
      updateAdminHeat(data.current_heat);
      loadLeaderboard();
    } catch (err) {
      if (isStateChangedMessage(err.message)) {
        reloadAfterStateChange("Could not start knockout");
        return;
      }
      showError("Could not start knockout: " + err.message);
    }
  });
}

// Reset Tournament — wipes matches and resets phase/knockout/frozen.
const resetTournamentBtn = document.getElementById("reset-tournament-btn");
if (resetTournamentBtn) {
  resetTournamentBtn.addEventListener("click", async () => {
    if (!confirm("Reset the tournament? This deletes every recorded match and clears the bracket.")) return;
    try {
      const resp = await fetch(API_BASE_URL + "/admin/reset-tournament", {
        method: "POST",
        headers: { "X-Admin-Token": adminToken },
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        throw new Error(detail.detail || "Server error " + resp.status);
      }
      loadAdminHeatInfo();
      loadHeatInfo();
      loadLeaderboard();
    } catch (err) {
      showError("Could not reset tournament: " + err.message);
    }
  });
}

// ── Admin ─────────────────────────────────────────────────────────────

let adminToken = null;

function updateAdminHeat(heatNum) {
  document.getElementById("admin-heat-number").textContent = heatNum;
}

function secondsToMinutes(seconds) {
  if (!Number.isFinite(seconds)) return null;
  return Math.max(1, Math.round(seconds / 60));
}

function setSettingInput(id, value) {
  const input = document.getElementById(id);
  if (!input) return;
  input.value = Number.isFinite(value) ? String(value) : "";
}

async function loadAdminHeatInfo() {
  try {
    const resp = await fetch(API_BASE_URL + "/heat");
    if (!resp.ok) return;
    const data = await resp.json();
    syncMode(data);
    updateAdminHeat(data.current_heat);
    // Settings come from the server only — a missing value leaves the field
    // blank rather than inventing a plausible number.
    setSettingInput("timer-duration", secondsToMinutes(data.timer_duration));
    setSettingInput("tables-count", data.tables);
    setSettingInput("max-cups-count", data.max_cups);
    setSettingInput("appg-min-games", data.appg_min_games);
    setSettingInput("vote-threshold-pct", data.vote_threshold_pct);
    clearSettingErrors();
    updateReshuffleState(data);
    const freezeCheckbox = document.getElementById("freeze-tournament-checkbox");
    if (freezeCheckbox) {
      freezeCheckbox.checked = !!data.frozen;
    }
  } catch (err) {
    // ignore
  }
}

document.getElementById("admin-login-btn").addEventListener("click", async () => {
  const pin = document.getElementById("admin-pin").value.trim();
  if (!pin) return;

  // Validate the PIN by making a lightweight admin call
  try {
    const resp = await fetch(API_BASE_URL + "/admin/verify", {
      method: "POST",
      headers: { "X-Admin-Token": pin },
    });
    if (!resp.ok) {
      document.getElementById("admin-error").classList.remove("hidden");
      setTimeout(() => document.getElementById("admin-error").classList.add("hidden"), 3000);
      return;
    }
    adminToken = pin;
    document.getElementById("admin-login").classList.add("hidden");
    document.getElementById("admin-panel").classList.remove("hidden");
    loadAdminHeatInfo();
    // Prime the public cache first so the admin render helpers can resolve
    // player-id → name and player team_id → team-name without racing.
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
  } catch (err) {
    showError("Could not verify PIN: " + err.message);
  }
});

// Allow pressing Enter in the PIN field
document.getElementById("admin-pin").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    document.getElementById("admin-login-btn").click();
  }
});

// ── Admin: Create Team ────────────────────────────────────────────────

document.getElementById("add-team-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = document.getElementById("new-team-name").value.trim();

  if (!name) {
    showError("Team name is required");
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/teams", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ name, member_ids: [] }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    document.getElementById("add-team-form").reset();
    const msg = document.getElementById("add-team-success");
    msg.classList.remove("hidden");
    setTimeout(() => msg.classList.add("hidden"), 3000);
    // Refresh the public cache so name/id lookups stay in sync, then
    // re-render the admin table.
    await loadTeamsAndPlayers();
    loadAdminTeams();
  } catch (err) {
    showError("Failed to create team: " + err.message);
  }
});

// ── Admin: Manage Teams ───────────────────────────────────────────────

async function loadAdminTeams() {
  try {
    const resp = await fetch(API_BASE_URL + "/teams");
    if (!resp.ok) throw new Error("Failed to load teams");
    const data = await resp.json();
    renderAdminTeams(data);
  } catch (err) {
    showError("Could not load teams: " + err.message);
  }
}

function renderAdminTeams(teams) {
  const tbody = document.getElementById("admin-teams-body");
  if (teams.length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty-msg">No teams yet</td></tr>';
    return;
  }
  tbody.innerHTML = teams
    .map(
      (t, i) => {
        const memberIds = t.member_ids || [];
        let membersCell;
        if (memberIds.length === 0) {
          membersCell = '<span class="muted">&mdash; (no members)</span>';
        } else {
          const names = memberIds
            .map((pid) => _playerNameById(playersCache || [], pid))
            .filter((n) => n.length > 0)
            .map(escapeHtml);
          membersCell = names.join(", ");
        }
        return `
    <tr>
      <td>${i + 1}</td>
      <td>${escapeHtml(t.name)}</td>
      <td>${membersCell}</td>
      <td><button class="btn-delete" onclick="deleteTeam('${t.id}')">✕</button></td>
    </tr>`;
      }
    )
    .join("");
}

async function deleteTeam(teamId) {
  if (!confirm("Are you sure you want to remove this team?")) return;

  try {
    const resp = await fetch(API_BASE_URL + "/teams/" + teamId, {
      method: "DELETE",
      headers: { "X-Admin-Token": adminToken },
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    // Detach cascades to players — refresh every roster-backed view.
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
  } catch (err) {
    showError("Failed to delete team: " + err.message);
  }
}

// ── Admin: Add Player ─────────────────────────────────────────────────

document.getElementById("add-player-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = document.getElementById("new-player-name").value.trim();

  if (!name) {
    showError("Player name is required");
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/players", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ name }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    document.getElementById("add-player-form").reset();
    const msg = document.getElementById("add-player-success");
    msg.classList.remove("hidden");
    setTimeout(() => msg.classList.add("hidden"), 3000);
    loadAdminPlayers();
    // Refresh the public Teams tab (which now hosts the Registered Players list).
    if (document.getElementById("tab-teams").classList.contains("active")) {
      loadTeamsAndPlayers();
    }
  } catch (err) {
    showError("Failed to add player: " + err.message);
  }
});

// ── Admin: Manage Players ─────────────────────────────────────────────

async function loadAdminPlayers() {
  try {
    const resp = await fetch(API_BASE_URL + "/players");
    if (!resp.ok) throw new Error("Failed to load players");
    const data = await resp.json();
    renderAdminPlayers(data);
  } catch (err) {
    showError("Could not load players: " + err.message);
  }
}

function renderAdminPlayers(players) {
  renderActivePlayers(players);
  const tbody = document.getElementById("admin-players-body");
  if (players.length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty-msg">No players yet</td></tr>';
    return;
  }
  tbody.innerHTML = players
    .map(
      (p, i) => {
        const teamName = _teamNameByPlayerId(teamsCache || [], p.team_id);
        const teamCell = p.team_id
          ? escapeHtml(teamName || "(unknown)")
          : '<span class="muted">Unassigned</span>';
        const currentTeamAttr = p.team_id ? escapeHtml(p.team_id) : "";
        return `
    <tr>
      <td>${i + 1}</td>
      <td>${escapeHtml(p.name)}</td>
      <td class="fixed-only">${teamCell}</td>
      <td class="admin-player-actions">
        <button class="btn-assign fixed-only" data-player-id="${escapeHtml(p.id)}" data-player-name="${escapeHtml(p.name)}" data-current-team-id="${currentTeamAttr}">Assign Team</button>
        <button class="btn-delete" onclick="deletePlayer('${p.id}')">&#10005;</button>
      </td>
    </tr>`;
      }
    )
    .join("");
}

async function deletePlayer(playerId) {
  if (!confirm("Are you sure you want to remove this player?")) return;

  // A stale 409 ("disable instead") from an earlier attempt must not linger.
  _clearWipeFeedback("wipe-players-feedback");
  try {
    const resp = await fetch(API_BASE_URL + "/players/" + playerId, {
      method: "DELETE",
      headers: { "X-Admin-Token": adminToken },
    });
    if (!resp.ok) {
      // 409: the player has match history and must be disabled instead. Show
      // the server's message next to the Manage Players list, not in the
      // page-top banner that can be scrolled out of view.
      _setWipeFeedback("wipe-players-feedback", await readErrorMessage(resp), "error");
      return;
    }
    // Deleting a player also strips them from their team's member_ids, so
    // the admin Teams view needs the refresh too.
    await loadTeamsAndPlayers();
    loadAdminPlayers();
    loadAdminTeams();
  } catch (err) {
    _setWipeFeedback("wipe-players-feedback", "Failed to delete player: " + err.message, "error");
  }
}

// ── Admin: Wipe all teams / players ───────────────────────────────────

function _clearWipeFeedback(feedbackId) {
  const el = document.getElementById(feedbackId);
  if (!el) return;
  el.textContent = "";
  el.classList.remove("error", "success");
  el.classList.add("hidden");
}

function _setWipeFeedback(feedbackId, msg, kind) {
  const el = document.getElementById(feedbackId);
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden", "error", "success");
  el.classList.add(kind);
  if (kind === "success") {
    setTimeout(() => { el.classList.add("hidden"); }, 3000);
  }
}

document.getElementById("wipe-teams-btn").addEventListener("click", async () => {
  if (!confirm("Wipe ALL teams? This deletes every team and unassigns every player. Cannot be undone.")) {
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/admin/teams", {
      method: "DELETE",
      headers: { "X-Admin-Token": adminToken },
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      const msg = typeof detail.detail === "string" ? detail.detail : "Server error " + resp.status;
      _setWipeFeedback("wipe-teams-feedback", msg, "error");
      return;
    }
    const data = await resp.json();
    _setWipeFeedback(
      "wipe-teams-feedback",
      `Wiped ${data.deleted} team${data.deleted === 1 ? "" : "s"}. All players are now unassigned.`,
      "success"
    );
    // Teams and player team_ids both changed — refresh every cache-backed view.
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
  } catch (err) {
    _setWipeFeedback("wipe-teams-feedback", "Failed to wipe teams: " + err.message, "error");
  }
});

document.getElementById("wipe-players-btn").addEventListener("click", async () => {
  if (!confirm("Wipe ALL players? This deletes every player and empties every team's roster. Cannot be undone.")) {
    return;
  }

  try {
    const resp = await fetch(API_BASE_URL + "/admin/players", {
      method: "DELETE",
      headers: { "X-Admin-Token": adminToken },
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      const msg = typeof detail.detail === "string" ? detail.detail : "Server error " + resp.status;
      _setWipeFeedback("wipe-players-feedback", msg, "error");
      return;
    }
    const data = await resp.json();
    _setWipeFeedback(
      "wipe-players-feedback",
      `Wiped ${data.deleted} player${data.deleted === 1 ? "" : "s"}. Every team roster is empty.`,
      "success"
    );
    // Players and team member_ids both changed — refresh every cache-backed view.
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
  } catch (err) {
    _setWipeFeedback("wipe-players-feedback", "Failed to wipe players: " + err.message, "error");
  }
});

// ── Admin: Game Settings ───────────────────────────────────────────────

const VOTE_THRESHOLD_MAX_PCT = 100;

function parsePositiveInt(raw) {
  if (raw === null || raw === undefined) return null;
  const trimmed = String(raw).trim();
  if (trimmed === "") return null;
  if (!/^-?\d+$/.test(trimmed)) return null;
  const n = parseInt(trimmed, 10);
  if (!Number.isFinite(n) || n < 1) return null;
  return n;
}

function setGameSettingsFeedback(msg, kind) {
  const el = document.getElementById("game-settings-feedback");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden", "error", "success");
  el.classList.add(kind);
  if (kind === "success") {
    setTimeout(() => { el.classList.add("hidden"); }, 3000);
  }
}

function clearGameSettingsFeedback() {
  const el = document.getElementById("game-settings-feedback");
  if (el) el.classList.add("hidden");
}

// Per-field inline validation: message under the input, aria-invalid on it.
function setSettingError(inputId, message) {
  const input = document.getElementById(inputId);
  const error = document.getElementById(inputId + "-error");
  if (!input || !error) return;
  input.setAttribute("aria-invalid", message ? "true" : "false");
  error.textContent = message;
  error.classList.toggle("hidden", !message);
}

function clearSettingErrors() {
  SETTING_FIELDS.forEach((f) => setSettingError(f.id, ""));
}

// Fields in the order they are saved. `shuffledOnly` fields are neither shown
// nor validated in fixed mode.
const SETTING_FIELDS = [
  { id: "timer-duration", label: "Match duration", unit: "a whole number of minutes (1 or more)" },
  { id: "tables-count", label: "Tables", unit: "a whole number (1 or more)" },
  { id: "max-cups-count", label: "Max cups", unit: "a whole number (1 or more)" },
  { id: "appg-min-games", label: "APPG threshold", unit: "a whole number of games (1 or more)", shuffledOnly: true },
  {
    id: "vote-threshold-pct",
    label: "Vote threshold",
    unit: `a whole percentage from 1 to ${VOTE_THRESHOLD_MAX_PCT}`,
    shuffledOnly: true,
    max: VOTE_THRESHOLD_MAX_PCT,
  },
];

// Returns {id: number} when every visible field is valid; otherwise marks each
// bad field inline and returns null.
function validateGameSettings() {
  const values = {};
  let isValid = true;
  for (const field of SETTING_FIELDS) {
    if (field.shuffledOnly && !isShuffledMode()) continue;
    const value = parsePositiveInt(document.getElementById(field.id).value);
    const isInRange = value !== null && (field.max === undefined || value <= field.max);
    if (!isInRange) {
      setSettingError(field.id, `${field.label} must be ${field.unit}.`);
      isValid = false;
    } else {
      setSettingError(field.id, "");
      values[field.id] = value;
    }
  }
  return isValid ? values : null;
}

SETTING_FIELDS.forEach((field) => {
  document.getElementById(field.id).addEventListener("input", () => setSettingError(field.id, ""));
});

async function postAdminJson(path, body) {
  const resp = await fetchRetryOnBusy(API_BASE_URL + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
    body: JSON.stringify(body),
  });
  if (!resp.ok) throw new Error(await readErrorMessage(resp));
}

document.getElementById("save-game-settings-btn").addEventListener("click", async () => {
  const btn = document.getElementById("save-game-settings-btn");
  clearGameSettingsFeedback();

  const values = validateGameSettings();
  if (values === null) return;

  const steps = [
    { label: "match duration", path: "/heat/timer-duration", body: { seconds: values["timer-duration"] * 60 } },
    { label: "tables", path: "/heat/tables", body: { count: values["tables-count"] } },
    { label: "max cups", path: "/heat/max-cups", body: { count: values["max-cups-count"] } },
  ];
  if (isShuffledMode()) {
    steps.push(
      { label: "APPG threshold", path: "/heat/appg-min-games", body: { count: values["appg-min-games"] } },
      { label: "vote threshold", path: "/heat/vote-threshold", body: { pct: values["vote-threshold-pct"] } },
    );
  }

  const saved = [];
  try {
    for (const step of steps) {
      try {
        await postAdminJson(step.path, step.body);
      } catch (err) {
        const prefix = saved.length > 0 ? `Saved ${saved.join(", ")}, but ` : "";
        throw new Error(`${prefix}${step.label} failed: ${err.message}`);
      }
      saved.push(step.label);
    }

    // Fixed mode: re-run matchmaking for the current heat so the new tables
    // count takes effect immediately (same as pressing "Set Heat" to the same
    // number). Shuffled mode has its own explicit "Reshuffle teams" action.
    if (!isShuffledMode()) {
      const heatResp = await fetch(API_BASE_URL + "/heat");
      const heatData = heatResp.ok ? await heatResp.json() : null;
      if (heatData) {
        await fetch(API_BASE_URL + "/heat/set", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
          body: JSON.stringify({ heat: heatData.current_heat }),
        });
      }
    }

    btn.textContent = "Saved!";
    setGameSettingsFeedback("Game settings saved.", "success");
    setTimeout(() => { btn.textContent = "Save Game Settings"; }, 2000);

    // Refresh the Next Heat tab so the new settings propagate to the
    // matchups and sitting-out list without requiring a tab switch.
    loadHeatInfo();
  } catch (err) {
    setGameSettingsFeedback(err.message, "error");
  }
});

// Reset-tournament: opens a modal with a 3s cooldown on the Confirm button.
// Cancel is always enabled.
(() => {
  const btn = document.getElementById("reset-tournament-btn");
  const modal = document.getElementById("reset-tournament-modal");
  const confirmBtn = document.getElementById("reset-tournament-confirm");
  const cancelBtn = document.getElementById("reset-tournament-cancel");
  const feedback = document.getElementById("reset-tournament-feedback");
  if (!btn || !modal || !confirmBtn || !cancelBtn) return;

  let countdownTimer = null;

  function closeModal() {
    modal.classList.add("hidden");
    if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
    confirmBtn.disabled = true;
    confirmBtn.textContent = "Confirm (3)";
  }

  btn.addEventListener("click", () => {
    modal.classList.remove("hidden");
    confirmBtn.disabled = true;
    let remaining = 3;
    confirmBtn.textContent = `Confirm (${remaining})`;
    countdownTimer = setInterval(() => {
      remaining -= 1;
      if (remaining <= 0) {
        clearInterval(countdownTimer); countdownTimer = null;
        confirmBtn.disabled = false;
        confirmBtn.textContent = "Confirm";
      } else {
        confirmBtn.textContent = `Confirm (${remaining})`;
      }
    }, 1000);
  });

  cancelBtn.addEventListener("click", closeModal);

  confirmBtn.addEventListener("click", async () => {
    if (confirmBtn.disabled) return;
    try {
      const resp = await fetch(API_BASE_URL + "/admin/reset-tournament", {
        method: "POST",
        headers: { "X-Admin-Token": adminToken },
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        throw new Error(detail.detail || "Server error " + resp.status);
      }
      closeModal();
      if (feedback) {
        feedback.textContent = "Tournament reset to Heat 1.";
        feedback.className = "inline-feedback success";
        setTimeout(() => feedback.classList.add("hidden"), 3000);
      }
      loadAdminHeatInfo();
      loadHeatInfo();
      loadMatches();
      loadLeaderboard();
    } catch (err) {
      if (feedback) {
        feedback.textContent = "Reset failed: " + err.message;
        feedback.className = "inline-feedback error";
      }
      closeModal();
    }
  });
})();

// Freeze-tournament checkbox: fires on change. Independent of the Save button
// because freezing should take effect immediately.
document.getElementById("freeze-tournament-checkbox").addEventListener("change", async (e) => {
  const frozen = e.target.checked;
  const feedback = document.getElementById("freeze-tournament-feedback");
  try {
    const resp = await fetch(API_BASE_URL + "/heat/frozen", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ frozen }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || "Server error " + resp.status);
    }
    if (feedback) {
      feedback.textContent = frozen ? "Tournament frozen." : "Tournament unfrozen.";
      feedback.className = "inline-feedback success";
      setTimeout(() => { feedback.classList.add("hidden"); }, 2000);
    }
  } catch (err) {
    // Revert the checkbox on failure.
    e.target.checked = !frozen;
    if (feedback) {
      feedback.textContent = "Failed to update freeze state: " + err.message;
      feedback.className = "inline-feedback error";
    }
  }
});

// ── Team / Player Highlight ───────────────────────────────────────────

function _persistHighlightState() {
  try {
    if (highlightedTeam) {
      localStorage.setItem(HIGHLIGHT_TEAM_KEY, highlightedTeam);
    } else {
      localStorage.removeItem(HIGHLIGHT_TEAM_KEY);
    }
    if (highlightedPlayer) {
      localStorage.setItem(HIGHLIGHT_PLAYER_KEY, highlightedPlayer);
    } else {
      localStorage.removeItem(HIGHLIGHT_PLAYER_KEY);
    }
  } catch (_) {
    // localStorage may be unavailable in private mode — silent fallback.
  }
}

function _clearAllHighlightCheckboxes() {
  document.querySelectorAll(".team-check, .player-check").forEach(cb => {
    cb.checked = false;
  });
}

function _syncHighlightCheckboxes() {
  document.querySelectorAll(".team-check").forEach(cb => {
    cb.checked = !!(highlightedTeam && cb.dataset.team === highlightedTeam);
  });
  document.querySelectorAll(".player-check").forEach(cb => {
    cb.checked = !!(highlightedPlayer && cb.dataset.player === highlightedPlayer);
  });
}

function applyTeamHighlight() {
  const cls = "team-highlight-text";

  // 1. Clear every existing highlight class before re-applying.
  document.querySelectorAll("." + cls).forEach(el => el.classList.remove(cls));

  // 2. Team-name glow. Matches team-name cells (team row, scoreboard row,
  //    matches history, matchup cards, register-score <select>).
  if (highlightedTeam) {
    // Teams tab team-name cell
    document.querySelectorAll("#teams-body .team-name-cell").forEach(el => {
      if (el.dataset.team === highlightedTeam) el.classList.add(cls);
    });

    // Leaderboard — team name is in col 2
    document.querySelectorAll("#leaderboard-body tr").forEach(tr => {
      const nameCell = tr.querySelector("td:nth-child(2)");
      if (nameCell && nameCell.textContent === highlightedTeam) nameCell.classList.add(cls);
    });

    // Match history — team1 (col 1) and team2 (col 3) after score columns merged
    document.querySelectorAll("#matches-body tr").forEach(tr => {
      const t1 = tr.querySelector("td:nth-child(1)");
      const t2 = tr.querySelector("td:nth-child(3)");
      if (t1 && t1.textContent === highlightedTeam) t1.classList.add(cls);
      if (t2 && t2.textContent === highlightedTeam) t2.classList.add(cls);
    });

    // Next-heat matchup cards
    document.querySelectorAll(".matchup-name").forEach(el => {
      if (el.textContent === highlightedTeam) el.classList.add(cls);
    });

    // Next-heat sitting-out list
    document.querySelectorAll("#heat-sitting-out-list li").forEach(el => {
      if (el.dataset.team === highlightedTeam) el.classList.add(cls);
    });

    // Next-heat forecast (fixed mode: team names)
    document.querySelectorAll(".next-team[data-team]").forEach(el => {
      if (el.dataset.team === highlightedTeam) el.classList.add(cls);
    });

    // Register Score dropdowns — glow the select when the active value matches
    ["team1_name", "team2_name"].forEach(id => {
      const sel = document.getElementById(id);
      if (sel && sel.value === highlightedTeam) sel.classList.add(cls);
    });
  }

  // 3. Player-name glow. Only individual member cells (never a whole team row)
  //    and the Registered Players table row itself.
  if (highlightedPlayer) {
    document.querySelectorAll("#teams-body .team-member-name").forEach(el => {
      if (el.dataset.player === highlightedPlayer) el.classList.add(cls);
    });
    document.querySelectorAll("#players-body .player-name-cell").forEach(el => {
      if (el.dataset.player === highlightedPlayer) el.classList.add(cls);
    });
    // Shuffled mode: individual names in heat tiles, the forecast, the
    // scoreboard, history and the Register Score lineup.
    document.querySelectorAll(".pname").forEach(el => {
      if (el.dataset.player === highlightedPlayer) el.classList.add(cls);
    });
  }
  updateSelfHint();
}

function _selectTeam(teamName) {
  highlightedTeam = teamName || null;
  highlightedPlayer = null;
  _persistHighlightState();
  _syncHighlightCheckboxes();
  applyTeamHighlight();
}

function _selectPlayer(playerName, teamName) {
  highlightedPlayer = playerName || null;
  highlightedTeam = teamName || null;
  _persistHighlightState();
  _syncHighlightCheckboxes();
  applyTeamHighlight();
}

function _clearHighlights() {
  highlightedTeam = null;
  highlightedPlayer = null;
  _persistHighlightState();
  _clearAllHighlightCheckboxes();
  applyTeamHighlight();
}

// Teams tab: toggle between Players view and Teams view.
function setTeamsTabView(view) {
  // Shuffled mode has no teams view — it is the Players tab only.
  const target = view === "teams" && !isShuffledMode() ? "teams" : "players";
  document.getElementById("teams-view-teams").classList.toggle("active", target === "teams");
  document.getElementById("teams-view-players").classList.toggle("active", target === "players");
  document.querySelectorAll(".teams-view-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.view === target);
  });
}

document.querySelectorAll(".teams-view-btn").forEach(btn => {
  btn.addEventListener("click", () => setTeamsTabView(btn.dataset.view));
});

// Click-to-select on name cells. Clicking an already-selected name clears it.
document.getElementById("teams-body").addEventListener("click", (e) => {
  const memberEl = e.target.closest(".team-member-name");
  if (memberEl) {
    const playerName = memberEl.dataset.player;
    if (highlightedPlayer === playerName) { _clearHighlights(); return; }
    const fromCache = (playersCache || []).find(p => p.name === playerName);
    const teamName = fromCache ? _teamNameByPlayerId(teamsCache || [], fromCache.team_id) : "";
    _selectPlayer(playerName, teamName);
    return;
  }
  const teamEl = e.target.closest(".team-name-cell");
  if (teamEl) {
    const teamName = teamEl.dataset.team;
    if (highlightedTeam === teamName && !highlightedPlayer) { _clearHighlights(); return; }
    _selectTeam(teamName);
  }
});

document.getElementById("players-body").addEventListener("change", (e) => {
  const target = e.target;
  if (!target.classList.contains("player-check")) return;
  if (target.checked) {
    const playerName = target.dataset.player;
    const fromCache = (playersCache || []).find(p => p.name === playerName);
    let teamName = target.dataset.team || "";
    if (fromCache) {
      teamName = _teamNameByPlayerId(teamsCache || [], fromCache.team_id);
    }
    _selectPlayer(playerName, teamName);
  } else {
    _clearHighlights();
  }
});

// Allow clicking anywhere on a player row to toggle highlight (not just the checkbox).
document.getElementById("players-body").addEventListener("click", (e) => {
  if (e.target.classList.contains("player-check")) return;
  const row = e.target.closest("tr");
  if (!row) return;
  const cb = row.querySelector(".player-check");
  if (!cb) return;
  cb.checked = !cb.checked;
  cb.dispatchEvent(new Event("change", { bubbles: true }));
});

function _restoreHighlightFromStorage() {
  let cachedTeam = null;
  let cachedPlayer = null;
  try {
    cachedTeam = localStorage.getItem(HIGHLIGHT_TEAM_KEY);
    cachedPlayer = localStorage.getItem(HIGHLIGHT_PLAYER_KEY);
  } catch (_) {
    return;
  }
  if (!cachedTeam && !cachedPlayer) return;

  const teamNames = (teamsCache || []).map(t => t.name);
  const playerNames = (playersCache || []).map(p => p.name);

  // Self-heal: if either cached value is missing from the current roster,
  // wipe both and exit (post-CSV-upload recovery path).
  const teamStillThere = !cachedTeam || teamNames.includes(cachedTeam);
  const playerStillThere = !cachedPlayer || playerNames.includes(cachedPlayer);
  if (!teamStillThere || !playerStillThere) {
    _clearHighlights();
    return;
  }

  if (cachedPlayer) {
    const playerRecord = (playersCache || []).find(p => p.name === cachedPlayer);
    const resolvedTeam = playerRecord
      ? _teamNameByPlayerId(teamsCache || [], playerRecord.team_id)
      : "";
    _selectPlayer(cachedPlayer, resolvedTeam);
  } else if (cachedTeam) {
    _selectTeam(cachedTeam);
  }
}

// ── Admin: Assign Team modal ──────────────────────────────────────────

// Captures the player currently being assigned. Null when the modal is idle.
let assignModalPlayerId = null;

function _setAssignModalFeedback(msg, kind) {
  const el = document.getElementById("assign-modal-feedback");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden", "error", "success");
  el.classList.add(kind);
}

function _clearAssignModalFeedback() {
  const el = document.getElementById("assign-modal-feedback");
  if (el) {
    el.classList.add("hidden");
    el.textContent = "";
  }
}

function _updateAssignModalTeamInfo() {
  const sel = document.getElementById("assign-team-select");
  const info = document.getElementById("assign-modal-team-info");
  if (!sel || !info) return;
  const teamId = sel.value;
  if (!teamId) {
    info.textContent = "";
    return;
  }
  const team = (teamsCache || []).find((t) => t.id === teamId);
  if (!team) {
    info.textContent = "";
    return;
  }
  const count = (team.member_ids || []).length;
  const noun = count === 1 ? "member" : "members";
  info.textContent = `${team.name} currently has ${count} ${noun}`;
}

function openAssignTeamModal(playerId, playerName, currentTeamId) {
  assignModalPlayerId = playerId;

  const nameEl = document.getElementById("assign-modal-player-name");
  if (nameEl) nameEl.textContent = playerName || "Player";

  const sel = document.getElementById("assign-team-select");
  if (sel) {
    const teams = (teamsCache || []).slice().sort((a, b) => a.name.localeCompare(b.name));
    const opts = ['<option value="">Unassigned</option>'].concat(
      teams.map((t) => `<option value="${escapeHtml(t.id)}">${escapeHtml(t.name)}</option>`)
    );
    sel.innerHTML = opts.join("");
    sel.value = currentTeamId || "";
  }

  _clearAssignModalFeedback();
  _updateAssignModalTeamInfo();

  const modal = document.getElementById("assign-team-modal");
  if (modal) modal.classList.remove("hidden");
}

function closeAssignTeamModal() {
  assignModalPlayerId = null;
  const modal = document.getElementById("assign-team-modal");
  if (modal) modal.classList.add("hidden");
  _clearAssignModalFeedback();
}

// Delegated click handler for the per-row "Assign Team" buttons in the
// Manage Players table. Delegation beats re-binding after every render.
document.getElementById("admin-players-body").addEventListener("click", (e) => {
  const btn = e.target.closest(".btn-assign");
  if (!btn) return;
  const playerId = btn.dataset.playerId || "";
  const playerName = btn.dataset.playerName || "";
  const currentTeamId = btn.dataset.currentTeamId || "";
  if (!playerId) return;
  openAssignTeamModal(playerId, playerName, currentTeamId);
});

document.getElementById("assign-team-select").addEventListener("change", _updateAssignModalTeamInfo);

document.getElementById("assign-team-cancel").addEventListener("click", () => {
  closeAssignTeamModal();
});

document.getElementById("assign-team-save").addEventListener("click", async () => {
  if (!assignModalPlayerId) return;
  const sel = document.getElementById("assign-team-select");
  const raw = sel ? sel.value : "";
  const teamId = raw === "" ? null : raw;

  try {
    const resp = await fetch(API_BASE_URL + "/players/" + assignModalPlayerId + "/team", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
      body: JSON.stringify({ team_id: teamId }),
    });
    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      const msg = typeof detail.detail === "string" ? detail.detail : "Server error " + resp.status;
      _setAssignModalFeedback(msg, "error");
      return;
    }
    closeAssignTeamModal();
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
  } catch (err) {
    _setAssignModalFeedback("Failed to assign team: " + err.message, "error");
  }
});

// ── Admin: Roster CSV upload ──────────────────────────────────────────

// The file reference held between preview and confirm.
let pendingRosterFile = null;

function _setRosterFeedback(msg, kind) {
  const el = document.getElementById("roster-upload-feedback");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden", "error", "success");
  el.classList.add(kind);
}

function _clearRosterFeedback() {
  const el = document.getElementById("roster-upload-feedback");
  if (el) {
    el.classList.add("hidden");
    el.textContent = "";
  }
}

function _renderRosterPreview(summary) {
  const wrapper = document.getElementById("roster-preview");
  const teamsList = document.getElementById("roster-preview-teams");
  const playersList = document.getElementById("roster-preview-players");
  const errorsWrap = document.getElementById("roster-preview-errors");
  if (!wrapper || !teamsList || !playersList || !errorsWrap) return;

  const teams = summary.created_teams || [];
  const players = summary.created_players || [];
  teamsList.innerHTML = teams.length
    ? teams.map((n) => `<li>${escapeHtml(n)}</li>`).join("")
    : '<li class="muted">None</li>';
  playersList.innerHTML = players.length
    ? players.map((n) => `<li>${escapeHtml(n)}</li>`).join("")
    : '<li class="muted">None</li>';

  const errorsUl = errorsWrap.querySelector("ul");
  if (errorsUl) errorsUl.innerHTML = "";
  errorsWrap.classList.add("hidden");

  wrapper.classList.remove("hidden");
}

function _renderRosterErrors(errors) {
  const wrapper = document.getElementById("roster-preview");
  const errorsWrap = document.getElementById("roster-preview-errors");
  const teamsList = document.getElementById("roster-preview-teams");
  const playersList = document.getElementById("roster-preview-players");
  if (!wrapper || !errorsWrap) return;
  if (teamsList) teamsList.innerHTML = '<li class="muted">None</li>';
  if (playersList) playersList.innerHTML = '<li class="muted">None</li>';
  const ul = errorsWrap.querySelector("ul");
  if (ul) {
    ul.innerHTML = (errors || [])
      .map((e) => `<li>Row ${e.row}: ${escapeHtml(e.reason)}</li>`)
      .join("");
  }
  errorsWrap.classList.remove("hidden");
  wrapper.classList.remove("hidden");
}

function _clearRosterPreview() {
  const wrapper = document.getElementById("roster-preview");
  if (wrapper) wrapper.classList.add("hidden");
  const errorsWrap = document.getElementById("roster-preview-errors");
  if (errorsWrap) errorsWrap.classList.add("hidden");
}

function _setConfirmEnabled(enabled) {
  const btn = document.getElementById("roster-confirm-btn");
  if (btn) btn.disabled = !enabled;
}

document.getElementById("roster-preview-btn").addEventListener("click", async () => {
  const input = document.getElementById("roster-csv-file");
  const file = input && input.files && input.files[0] ? input.files[0] : null;

  if (!file) {
    _setRosterFeedback("Select a CSV file first.", "error");
    _setConfirmEnabled(false);
    return;
  }

  _clearRosterFeedback();
  _clearRosterPreview();
  _setConfirmEnabled(false);

  const fd = new FormData();
  fd.append("file", file);

  try {
    const resp = await fetch(API_BASE_URL + "/admin/teams/upload-csv?dry_run=true", {
      method: "POST",
      headers: { "X-Admin-Token": adminToken },
      body: fd,
    });

    if (resp.status === 413) {
      _setRosterFeedback("File too large (256 KiB max)", "error");
      pendingRosterFile = null;
      return;
    }

    if (resp.status === 400) {
      const detail = await resp.json().catch(() => ({}));
      const body = detail && detail.detail ? detail.detail : {};
      const rowErrors = Array.isArray(body.errors) ? body.errors : [];
      _setRosterFeedback("Can't ingest malformed CSV file", "error");
      _renderRosterErrors(rowErrors);
      pendingRosterFile = null;
      return;
    }

    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      const msg =
        typeof detail.detail === "string" ? detail.detail : "Server error " + resp.status;
      _setRosterFeedback(msg, "error");
      pendingRosterFile = null;
      return;
    }

    const summary = await resp.json();
    _renderRosterPreview(summary);
    pendingRosterFile = file;
    _setConfirmEnabled(true);
    _setRosterFeedback(
      "Preview OK. Review the lists, then press Confirm replacement to wipe and import.",
      "success"
    );
  } catch (err) {
    _setRosterFeedback("Upload failed: " + err.message, "error");
    pendingRosterFile = null;
  }
});

document.getElementById("roster-confirm-btn").addEventListener("click", async () => {
  if (!pendingRosterFile) {
    _setRosterFeedback("Upload and preview a file first.", "error");
    return;
  }
  if (!confirm("Replace the entire roster? This wipes teams, players, matches, and heat state.")) {
    return;
  }

  const fd = new FormData();
  fd.append("file", pendingRosterFile);

  try {
    const resp = await fetch(API_BASE_URL + "/admin/teams/upload-csv", {
      method: "POST",
      headers: { "X-Admin-Token": adminToken },
      body: fd,
    });

    if (resp.status === 413) {
      _setRosterFeedback("File too large (256 KiB max)", "error");
      return;
    }

    if (resp.status === 400) {
      const detail = await resp.json().catch(() => ({}));
      const body = detail && detail.detail ? detail.detail : {};
      const rowErrors = Array.isArray(body.errors) ? body.errors : [];
      _setRosterFeedback("Can't ingest malformed CSV file", "error");
      _renderRosterErrors(rowErrors);
      return;
    }

    if (!resp.ok) {
      const detail = await resp.json().catch(() => ({}));
      const msg =
        typeof detail.detail === "string" ? detail.detail : "Server error " + resp.status;
      _setRosterFeedback(msg, "error");
      return;
    }

    const summary = await resp.json();
    const teamCount = (summary.created_teams || []).length;
    const playerCount = (summary.created_players || []).length;
    _setRosterFeedback(
      `Roster replaced. ${teamCount} teams and ${playerCount} players created.`,
      "success"
    );
    _clearRosterPreview();
    pendingRosterFile = null;
    _setConfirmEnabled(false);
    const input = document.getElementById("roster-csv-file");
    if (input) input.value = "";

    // Refresh every cache-backed view since everything was just replaced.
    await loadTeamsAndPlayers();
    loadAdminTeams();
    loadAdminPlayers();
    loadAdminHeatInfo();
    loadMatches();
    loadLeaderboard();
    loadHeatInfo();
  } catch (err) {
    _setRosterFeedback("Confirm failed: " + err.message, "error");
  }
});

// Initial load
startHeatPolling();
loadCurrentHeat();
loadTeamsAndPlayers().then(_restoreHighlightFromStorage);
