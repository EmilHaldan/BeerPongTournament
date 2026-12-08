/* ── Tournament mode: state, switch + confirmation flow, shuffled-only admin ──
   Loaded before app.js. Everything here that touches app.js globals
   (adminToken, loadHeatInfo, renderHeatInfo, ...) does so inside functions that
   run after both scripts have loaded. */

const MODE_FIXED = "fixed";
const MODE_SHUFFLED = "shuffled";
const MODE_LABELS = { fixed: "Fixed Teams", shuffled: "Shuffled Teams" };
const MODE_CACHE_KEY = "beerpong.mode";
const MODE_ACCEPT_DELAY_MS = 5000;
const MODE_COUNTDOWN_TICK_MS = 200;
const MODE_WATCH_INTERVAL_MS = 5000;

// Last mode confirmed by the server. Null until the first /heat response lands.
let currentMode = null;

function isValidMode(value) {
  return value === MODE_FIXED || value === MODE_SHUFFLED;
}

// Source of truth for "which UI is showing" — the body attribute drives all
// `.fixed-only` / `.shuffled-only` CSS, and may be primed from the cache.
function isShuffledMode() {
  return document.body.dataset.mode === MODE_SHUFFLED;
}

// FastAPI errors are either {detail: "text"} or {detail: [{msg: "..."}]}.
async function readErrorMessage(resp) {
  const body = await resp.json().catch(() => ({}));
  const detail = body && body.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    return detail.map((d) => (d && d.msg) || "Invalid request").join("; ");
  }
  return "Server error " + resp.status;
}

// ── Painting the mode into the DOM ───────────────────────────────────

// The Scoreboard's explanation while the mode is still unknown. One persistent
// role="status" element whose text is swapped (a status region that is toggled with
// display:none is often not announced); empty once the mode is known.
const SCOREBOARD_STATUS_CONNECTING = "Connecting to the server…";
const SCOREBOARD_STATUS_FAILED = "Couldn’t load the leaderboard yet. Still trying…";

function updateScoreboardStatus() {
  const el = document.getElementById("scoreboard-status");
  if (!el) return;
  let text = "";
  if (document.body.dataset.mode === "unknown") {
    text = document.body.dataset.labelsNeutral
      ? SCOREBOARD_STATUS_FAILED
      : SCOREBOARD_STATUS_CONNECTING;
  }
  if (el.textContent !== text) el.textContent = text;
}

function paintMode(mode) {
  document.body.dataset.mode = mode;
  delete document.body.dataset.labelsNeutral;
  updateScoreboardStatus();
  document.querySelectorAll("[data-label-fixed]").forEach((el) => {
    el.textContent = mode === MODE_SHUFFLED ? el.dataset.labelShuffled : el.dataset.labelFixed;
  });

  // The hidden team pickers must not block submit in shuffled mode (a required
  // control that is display:none cannot be focused, so the browser would refuse
  // to submit with no visible message).
  document.querySelectorAll("#match-form select[name$='_name']").forEach((el) => {
    el.required = mode === MODE_FIXED;
  });

  const switchBtn = document.getElementById("mode-switch");
  if (switchBtn) {
    switchBtn.setAttribute("aria-checked", mode === MODE_SHUFFLED ? "true" : "false");
    switchBtn.disabled = false;
  }
  const fixedLabel = document.getElementById("mode-label-fixed");
  const shuffledLabel = document.getElementById("mode-label-shuffled");
  if (fixedLabel) fixedLabel.classList.toggle("active", mode === MODE_FIXED);
  if (shuffledLabel) shuffledLabel.classList.toggle("active", mode === MODE_SHUFFLED);
  const hint = document.getElementById("mode-switch-hint");
  if (hint) {
    hint.textContent =
      `Running in ${MODE_LABELS[mode]}. Switching wipes all matches and heat progress ` +
      "and resets settings to the other mode's defaults.";
  }
}

// The first /heat sync failed (server down, offline): the mode-dependent labels
// would stay blank forever, so give them a neutral wording until a sync lands.
const NEUTRAL_TAB_LABEL = "Roster";

function showNeutralLabels() {
  if (currentMode !== null || document.body.dataset.mode !== "unknown") return;
  document.body.dataset.labelsNeutral = "true";
  updateScoreboardStatus();
  document.querySelectorAll("[data-label-fixed]").forEach((el) => {
    el.textContent = NEUTRAL_TAB_LABEL;
  });
}

updateScoreboardStatus();

// Prime from the last known mode so the Teams/Players label doesn't flicker
// on reload. The first /heat response corrects it if the cache is stale.
(() => {
  try {
    const cached = localStorage.getItem(MODE_CACHE_KEY);
    if (isValidMode(cached)) paintMode(cached);
  } catch (_) {
    // localStorage unavailable (private mode) — the first poll sets the mode.
  }
})();

// Called with every HeatInfo the app receives (polls and admin responses).
function syncMode(heatInfo) {
  noteHeatSettings(heatInfo);
  const next = heatInfo && heatInfo.mode;
  if (!isValidMode(next) || next === currentMode) return;
  const previous = currentMode;
  currentMode = next;
  paintMode(next);
  try {
    localStorage.setItem(MODE_CACHE_KEY, next);
  } catch (_) {
    // Cache is a convenience only.
  }
  if (previous !== null) onModeChanged(next);
}

// The mode flipped (this device or another): everything role- and
// mode-dependent must be re-fetched because the server wiped and reset state.
function onModeChanged(next) {
  const modal = document.getElementById("mode-modal");
  if (modal && !modal.classList.contains("hidden")) {
    closeModeModal();
    showError(`Tournament mode was changed to ${MODE_LABELS[next]} from another device.`);
  }
  setTeamsTabView("players");
  resetShuffledState();
  loadTeamsAndPlayers();
  loadMatches();
  loadLeaderboard();
  if (adminToken) {
    loadAdminHeatInfo();
    loadAdminTeams();
    loadAdminPlayers();
  }
}

// Tabs that don't poll /heat (Scoreboard, History, Teams, Rules) would
// otherwise only learn about a mode change on the next tab switch.
setInterval(async () => {
  if (document.hidden || heatPollInterval || registerPollInterval) return;
  try {
    const resp = await fetch(API_BASE_URL + "/heat");
    if (!resp.ok) throw new Error("Server error " + resp.status);
    syncMode(await resp.json());
  } catch (err) {
    console.warn("Mode check failed:", err);
    showNeutralLabels();
  }
}, MODE_WATCH_INTERVAL_MS);

// ── Mode switch modal: warning + countdown -> PIN re-entry -> POST ───

let modeModalTarget = null;
let modeCountdownTimer = null;
let modeModalOpener = null;
// In-flight guard for POST /admin/mode: set synchronously on submit so a second
// Enter/click cannot start a second wipe, and aborted when the modal closes so a
// late success is never applied to a modal the user already dismissed.
let modeSwitchInFlight = false;
let modeSwitchAbort = null;

function modeEl(id) {
  return document.getElementById(id);
}

function setModeModalFeedback(message) {
  const el = modeEl("mode-modal-feedback");
  if (!el) return;
  if (!message) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.textContent = message;
  el.className = "inline-feedback error";
}

function stopModeCountdown() {
  if (modeCountdownTimer) {
    clearInterval(modeCountdownTimer);
    modeCountdownTimer = null;
  }
}

function startModeCountdown() {
  const text = modeEl("mode-countdown-text");
  const fill = modeEl("mode-countdown-fill");
  const acceptBtn = modeEl("mode-accept");
  const status = modeEl("mode-modal-status");
  stopModeCountdown();

  // Restart the CSS bar animation (reflow between remove and add).
  fill.classList.remove("running");
  void fill.offsetWidth;
  fill.classList.add("running");

  const endAt = Date.now() + MODE_ACCEPT_DELAY_MS;
  const tick = () => {
    const remainingMs = endAt - Date.now();
    if (remainingMs <= 0) {
      stopModeCountdown();
      text.textContent = "You can accept now.";
      acceptBtn.classList.remove("hidden");
      status.textContent = "The Accept button is now available.";
      return;
    }
    text.textContent = `Accept appears in ${Math.ceil(remainingMs / 1000)}s`;
  };
  tick();
  modeCountdownTimer = setInterval(tick, MODE_COUNTDOWN_TICK_MS);
}

function isModeModalOpen() {
  const modal = modeEl("mode-modal");
  return !!modal && !modal.classList.contains("hidden");
}

const MODE_FOCUSABLE =
  'button:not([disabled]), input:not([disabled]), [href], select:not([disabled]), [tabindex]:not([tabindex="-1"])';

// Visible, enabled controls inside the dialog, in tab order.
function modeModalFocusables() {
  const content = modeEl("mode-modal").querySelector(".modal-content");
  return [...content.querySelectorAll(MODE_FOCUSABLE)].filter((el) => el.offsetParent !== null);
}

// While the modal is open: Escape closes from anywhere, Tab wraps inside the
// dialog, and focus that ends up outside it (e.g. after clicking plain text,
// which moves it to <body>) is pulled back in.
function handleModeModalKeydown(e) {
  if (!isModeModalOpen()) return;
  if (e.key === "Escape") {
    e.preventDefault();
    closeModeModal();
    return;
  }
  if (e.key !== "Tab") return;
  const items = modeModalFocusables();
  if (items.length === 0) {
    e.preventDefault();
    return;
  }
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  const inside = items.includes(active);
  if (e.shiftKey && (active === first || !inside)) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && (active === last || !inside)) {
    e.preventDefault();
    first.focus();
  }
}

function handleModeModalFocusIn(e) {
  if (!isModeModalOpen()) return;
  if (modeEl("mode-modal").contains(e.target)) return;
  const items = modeModalFocusables();
  if (items.length > 0) items[0].focus();
}

function openModeModal() {
  if (!isValidMode(currentMode)) return;
  // Safari/iOS does not focus a tapped button, so activeElement can be <body>
  // (or <html>). That is "no opener": closing falls back to #mode-switch.
  const opener = document.activeElement;
  const isRealOpener =
    opener && opener !== document.body && opener !== document.documentElement;
  modeModalOpener = isRealOpener ? opener : null;
  modeModalTarget = currentMode === MODE_FIXED ? MODE_SHUFFLED : MODE_FIXED;
  const label = MODE_LABELS[modeModalTarget];
  modeEl("mode-modal-title").textContent = `Switch to ${label}?`;
  modeEl("mode-modal-target").textContent = label;
  modeEl("mode-step-warning").classList.remove("hidden");
  modeEl("mode-step-pin").classList.add("hidden");
  modeEl("mode-accept").classList.add("hidden");
  modeEl("mode-confirm").classList.add("hidden");
  modeEl("mode-confirm").disabled = false;
  modeEl("mode-pin").value = "";
  modeEl("mode-modal-status").textContent = "";
  setModeModalFeedback("");
  modeEl("mode-modal").classList.remove("hidden");
  document.addEventListener("keydown", handleModeModalKeydown);
  document.addEventListener("focusin", handleModeModalFocusIn);
  startModeCountdown();
  modeEl("mode-cancel").focus();
}

function closeModeModal() {
  stopModeCountdown();
  document.removeEventListener("keydown", handleModeModalKeydown);
  document.removeEventListener("focusin", handleModeModalFocusIn);
  // Dismissing mid-request: stop waiting for the response and ignore it. The
  // server may still have applied the switch; the next /heat sync repaints.
  const wasInFlight = modeSwitchInFlight;
  if (modeSwitchAbort) modeSwitchAbort.abort();
  modeSwitchAbort = null;
  modeSwitchInFlight = false;
  modeModalTarget = null;
  const modal = modeEl("mode-modal");
  if (modal) modal.classList.add("hidden");
  const pin = modeEl("mode-pin");
  if (pin) pin.value = "";
  const confirmBtn = modeEl("mode-confirm");
  if (confirmBtn) confirmBtn.disabled = false;
  // Return focus to whatever opened the dialog (the mode switch).
  const target = modeModalOpener && modeModalOpener.isConnected ? modeModalOpener : modeEl("mode-switch");
  modeModalOpener = null;
  if (target) target.focus();
  if (wasInFlight) loadHeatInfo();
}

function showModePinStep() {
  modeEl("mode-step-warning").classList.add("hidden");
  modeEl("mode-accept").classList.add("hidden");
  modeEl("mode-step-pin").classList.remove("hidden");
  modeEl("mode-confirm").classList.remove("hidden");
  modeEl("mode-modal-title").textContent = `Confirm switch to ${MODE_LABELS[modeModalTarget]}`;
  setModeModalFeedback("");
  modeEl("mode-pin").focus();
}

async function confirmModeSwitch() {
  if (modeSwitchInFlight) return;
  const target = modeModalTarget;
  const pin = modeEl("mode-pin").value.trim();
  if (!target) return;
  if (!pin) {
    setModeModalFeedback("Enter the admin PIN to continue.");
    return;
  }
  const confirmBtn = modeEl("mode-confirm");
  const controller = new AbortController();
  modeSwitchInFlight = true;
  modeSwitchAbort = controller;
  confirmBtn.disabled = true;
  try {
    const resp = await fetch(API_BASE_URL + "/admin/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Admin-Token": pin },
      body: JSON.stringify({ mode: target }),
      signal: controller.signal,
    });
    if (resp.status === 403) {
      setModeModalFeedback("Incorrect PIN. The mode was not changed.");
      modeEl("mode-pin").select();
      return;
    }
    if (!resp.ok) throw new Error(await readErrorMessage(resp));
    const data = await resp.json();
    // The modal was dismissed while we waited: do not apply a stale success.
    if (controller.signal.aborted) return;
    modeSwitchInFlight = false;
    modeSwitchAbort = null;
    closeModeModal();
    applyHeatInfoFromAction(data);
    loadAdminHeatInfo();
    loadAdminPlayers();
    loadAdminTeams();
    loadMatches();
    loadLeaderboard();
  } catch (err) {
    if (controller.signal.aborted) return;
    setModeModalFeedback("Could not switch mode: " + err.message);
  } finally {
    if (modeSwitchAbort === controller) {
      modeSwitchInFlight = false;
      modeSwitchAbort = null;
      confirmBtn.disabled = false;
    }
  }
}

modeEl("mode-switch").addEventListener("click", openModeModal);
modeEl("mode-cancel").addEventListener("click", closeModeModal);
modeEl("mode-accept").addEventListener("click", showModePinStep);
modeEl("mode-confirm").addEventListener("click", confirmModeSwitch);
modeEl("mode-pin").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    confirmModeSwitch();
  }
});

// ── Shuffled admin: reshuffle teams ──────────────────────────────────

let reshuffleBusy = false;

function setInlineFeedback(id, message, kind) {
  const el = modeEl(id);
  if (!el) return;
  if (!message) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  el.textContent = message;
  el.className = "inline-feedback " + kind;
}

// Reshuffle is only allowed until the first score of the heat is registered.
function updateReshuffleState(heatInfo) {
  const btn = modeEl("reshuffle-btn");
  const hint = modeEl("reshuffle-hint");
  if (!btn || !hint) return;
  const hasScore = (heatInfo.matchups || []).some((m) => m.recorded);
  btn.disabled = hasScore || reshuffleBusy;
  hint.textContent = hasScore
    ? "Reshuffle is disabled: a score is already registered for this heat."
    : "Redraws the teams on every table for the current heat. Available until the first score is registered.";
}

modeEl("reshuffle-btn").addEventListener("click", async () => {
  if (!confirm("Reshuffle the teams for the current heat? Every table gets new teams.")) return;
  const btn = modeEl("reshuffle-btn");
  reshuffleBusy = true;
  btn.disabled = true;
  setInlineFeedback("reshuffle-feedback", "", "");
  try {
    const resp = await fetchRetryOnBusy(API_BASE_URL + "/heat/reshuffle", {
      method: "POST",
      headers: { "X-Admin-Token": adminToken },
    });
    if (!resp.ok) throw new Error(await readErrorMessage(resp));
    const data = await resp.json().catch(() => null);
    if (data && typeof data.current_heat === "number") {
      applyHeatInfoFromAction(data);
    } else {
      loadHeatInfo();
    }
    setInlineFeedback("reshuffle-feedback", "Teams reshuffled.", "success");
    setTimeout(() => setInlineFeedback("reshuffle-feedback", "", ""), 3000);
  } catch (err) {
    setInlineFeedback("reshuffle-feedback", "Reshuffle failed: " + err.message, "error");
  } finally {
    reshuffleBusy = false;
    loadHeatInfo();
  }
});

// ── Shuffled admin: per-player active toggles ────────────────────────

function updateActivePlayersSummary() {
  const heading = modeEl("active-players-heading");
  const boxes = document.querySelectorAll("#active-players-list input.switch");
  if (!heading) return;
  const activeCount = [...boxes].filter((b) => b.checked).length;
  heading.textContent =
    boxes.length === 0
      ? "Players in rotation"
      : `Players in rotation (${activeCount} of ${boxes.length} active)`;
}

function renderActivePlayers(players) {
  const list = modeEl("active-players-list");
  if (!list) return;
  if (!players || players.length === 0) {
    list.innerHTML = '<li class="empty-msg">No players yet</li>';
    updateActivePlayersSummary();
    return;
  }
  const sorted = players.slice().sort((a, b) => a.name.localeCompare(b.name));
  list.innerHTML = sorted
    .map(
      (p) => `
    <li class="active-player-row">
      <label class="active-player-label">
        <span class="active-player-name">${escapeHtml(p.name)}</span>
        <input type="checkbox" class="switch" role="switch" data-player-id="${escapeHtml(p.id)}"
          ${p.active === false ? "" : "checked"} />
      </label>
    </li>`
    )
    .join("");
  updateActivePlayersSummary();
}

modeEl("active-players-list").addEventListener("change", async (e) => {
  const input = e.target.closest("input.switch");
  if (!input) return;
  const active = input.checked;
  input.disabled = true;
  setInlineFeedback("active-players-feedback", "", "");
  try {
    const resp = await fetch(
      API_BASE_URL + "/players/" + encodeURIComponent(input.dataset.playerId) + "/active",
      {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Admin-Token": adminToken },
        body: JSON.stringify({ active }),
      }
    );
    if (!resp.ok) throw new Error(await readErrorMessage(resp));
    updateActivePlayersSummary();
    // The forecast and heat info depend on who is in rotation.
    loadHeatInfo();
  } catch (err) {
    input.checked = !active;
    setInlineFeedback("active-players-feedback", "Could not update player: " + err.message, "error");
  } finally {
    input.disabled = false;
    input.focus();
  }
});
