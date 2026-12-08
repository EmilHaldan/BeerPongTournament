/* ── Shuffled Teams UI: heat tiles, next heat, register, scoreboard, history ──
   Loaded after mode.js and before app.js. Everything here that touches app.js
   globals (currentMatchups, playersCache, highlightedPlayer, ...) does so inside
   functions that run after all scripts have loaded.

   Player names are user-supplied: every name reaches the DOM through
   escapeHtml() (which also escapes quotes, so it is safe in attributes). */

const NO_VALUE = "–"; // en dash: "no value yet"
const TEAM_SEPARATOR = " & ";
const STATS_REFRESH_TICKS = 5; // heat poll ticks (1s each) between stats refreshes
const MEDALS = ["\u{1F947}", "\u{1F948}", "\u{1F949}"]; // gold, silver, bronze

const shuffledState = {
  // Last GET /leaderboard/players. `list` keeps the server's order (= rank).
  stats: { status: "idle", error: "", list: [], byId: new Map() },
  statsSeq: 0,
  statsInFlight: false,
  appgMinGames: null,
  heatInfo: null,
  // Register Score: the table the user picked (or that was pre-selected).
  registerHeat: null,
  registerTable: null,
  pickerSignature: "",
};

// ── Small shared helpers ─────────────────────────────────────────────

// Escapes quotes as well as <, > and &, so the result is safe both as element
// text and inside a double- or single-quoted attribute value.
const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

function escapeHtml(text) {
  if (text === null || text === undefined) return "";
  return String(text).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}

const renderedHtml = new WeakMap();

// Assign innerHTML only when it changed, so a 1s poll neither restarts CSS
// transitions nor throws away keyboard focus.
function setHtmlIfChanged(el, html) {
  if (renderedHtml.get(el) === html) return false;
  renderedHtml.set(el, html);
  el.innerHTML = html;
  return true;
}

// Same idea for plain text: re-assigning an identical textContent replaces the text
// node, which a live region would announce again.
function setTextIfChanged(el, text) {
  if (el && el.textContent !== text) el.textContent = text;
}

// Re-apply the expanded/collapsed state of every tile from `expandedMatchups`.
// The card carries `data-expanded` (drives the CSS); the real <button> inside it
// carries `aria-expanded`, and the stats panel is only visible when expanded.
function syncExpandedCards(container) {
  container.querySelectorAll(".matchup-card[data-matchup-key]").forEach((card) => {
    const isExpanded = expandedMatchups.has(card.dataset.matchupKey);
    card.setAttribute("data-expanded", isExpanded ? "true" : "false");
    const toggle = card.querySelector(".matchup-toggle");
    if (toggle) toggle.setAttribute("aria-expanded", isExpanded ? "true" : "false");
  });
}

// Single write path for #heat-matchups (fixed and shuffled): skips identical
// renders and puts keyboard focus back on the toggle button that had it.
function commitHeatHtml(container, html) {
  const active = document.activeElement;
  const hadFocus = !!active && container.contains(active);
  const focusKey = hadFocus ? active.dataset.matchupKey : null;
  const changed = setHtmlIfChanged(container, html);
  syncExpandedCards(container);
  if (changed && focusKey) {
    const toggles = [...container.querySelectorAll(".matchup-toggle")];
    const again = toggles.find((t) => t.dataset.matchupKey === focusKey);
    if (again) again.focus({ preventScroll: true });
  }
}

// ids for aria-controls: positional (team names are user input), unique per list.
function panelId(prefix, index) {
  return `${prefix}-panel-${index}`;
}

function formatDecimal(value) {
  return Number.isFinite(value) ? value.toFixed(1) : NO_VALUE;
}

function formatCount(value) {
  return Number.isFinite(value) ? String(value) : NO_VALUE;
}

function tableOf(matchup, index) {
  return Number.isInteger(matchup.table) ? matchup.table : index + 1;
}

function playerNameHtml(name, extraClass) {
  const cls = extraClass ? "pname " + extraClass : "pname";
  return `<span class="${cls}" data-player="${escapeHtml(name)}">${escapeHtml(name)}</span>`;
}

function playerNamesHtml(names, extraClass) {
  return names
    .map((n) => playerNameHtml(n, extraClass))
    .join('<span class="amp"> &amp; </span>');
}

// "Alice & Bob" -> ["Alice", "Bob"]. Only a fallback: a name containing " & "
// itself splits into the wrong number of parts; then the whole string is kept as
// one (still safe, just not individually highlightable).
function splitTeamName(teamName, expectedCount) {
  const parts = String(teamName).split(TEAM_SEPARATOR);
  return expectedCount > 0 && parts.length === expectedCount ? parts : [String(teamName)];
}

function nameForPlayerId(playerId) {
  const fromStats = shuffledState.stats.byId.get(playerId);
  if (fromStats) return fromStats.name;
  const fromRoster = _playerNameById(playersCache || [], playerId);
  return fromRoster || null;
}

// [{id, name}] in the display order of the server's team name. The ids are the
// source of truth: the server builds `*_player_ids` in the same order as the names
// in the "A & B" label, so a player whose own name contains " & " still resolves
// to one entry. Only when an id cannot be resolved (roster/stats not loaded yet)
// does this fall back to splitting the label; `id` is then null where it cannot
// be matched safely (that player simply has no stats).
function resolveTeamPlayers(teamName, playerIds) {
  const ids = playerIds || [];
  const resolved = ids.map((id) => ({ id, name: nameForPlayerId(id) }));
  if (resolved.length > 0 && resolved.every((p) => p.name !== null)) return resolved;

  const parts = splitTeamName(teamName, ids.length);
  if (parts.length === ids.length) {
    const remaining = [...ids];
    return parts.map((name) => {
      const at = remaining.findIndex((id) => nameForPlayerId(id) === name);
      return { id: at >= 0 ? remaining.splice(at, 1)[0] : null, name };
    });
  }
  return [{ id: null, name: String(teamName) }];
}

function teamPlayerNames(teamName, playerIds) {
  return resolveTeamPlayers(teamName, playerIds).map((p) => p.name);
}

function matchupHasPlayer(matchup, playerName) {
  if (!playerName) return false;
  return [
    ...teamPlayerNames(matchup.team1_name, matchup.team1_player_ids),
    ...teamPlayerNames(matchup.team2_name, matchup.team2_player_ids),
  ].includes(playerName);
}

// Called with every HeatInfo (via syncMode).
function noteHeatSettings(heatInfo) {
  if (!heatInfo || !Number.isInteger(heatInfo.appg_min_games)) return;
  if (shuffledState.appgMinGames === heatInfo.appg_min_games) return;
  shuffledState.appgMinGames = heatInfo.appg_min_games;
  renderAppgHint();
}

// The server wiped everything (mode switch): forget what we knew.
function resetShuffledState() {
  shuffledState.stats = { status: "idle", error: "", list: [], byId: new Map() };
  shuffledState.heatInfo = null;
  shuffledState.registerHeat = null;
  shuffledState.registerTable = null;
  shuffledState.pickerSignature = "";
  if (isShuffledMode()) loadPlayerStats().then(rerenderShuffledViews);
}

// ── Player stats (GET /leaderboard/players) ──────────────────────────

// Resolves to true on success. On failure the last good data is kept but the
// status flips to "error" so the UI says the numbers may be out of date.
async function loadPlayerStats() {
  const seq = ++shuffledState.statsSeq;
  shuffledState.statsInFlight = true;
  try {
    const resp = await fetch(API_BASE_URL + "/leaderboard/players");
    if (!resp.ok) throw new Error(await readErrorMessage(resp));
    const list = await resp.json();
    if (seq !== shuffledState.statsSeq) return true; // a newer request owns the state
    shuffledState.stats = {
      status: "loaded",
      error: "",
      list,
      byId: new Map(list.map((entry) => [entry.player_id, entry])),
    };
    return true;
  } catch (err) {
    console.warn("Could not load player stats:", err);
    if (seq === shuffledState.statsSeq) {
      shuffledState.stats = { ...shuffledState.stats, status: "error", error: err.message };
    }
    return false;
  } finally {
    if (seq === shuffledState.statsSeq) shuffledState.statsInFlight = false;
  }
}

function ensurePlayerStats() {
  const st = shuffledState.stats;
  if (st.status === "idle" && !shuffledState.statsInFlight) {
    loadPlayerStats().then(rerenderShuffledViews);
  }
}

// The stats are only polled while the tiles can be seen.
function isHeatTabVisible() {
  const tab = document.getElementById("tab-nextheat");
  return !!tab && tab.classList.contains("active");
}

// Called from the heat poll: refresh the tile stats every few ticks, but only
// while the Heat tab is showing (the Admin tab shares the poll).
function refreshStatsOnPollTick(tick) {
  if (!isShuffledMode() || !isHeatTabVisible()) return;
  if (tick % STATS_REFRESH_TICKS === 0) loadPlayerStats().then(rerenderShuffledViews);
}

// ── Heat tab: one tile per table ─────────────────────────────────────

function statRowHtml(label, valueHtml) {
  return `<div class="stat-row"><dt>${label}</dt><dd>${valueHtml}</dd></div>`;
}

function playerStatCardHtml(player) {
  const entry = player.id ? shuffledState.stats.byId.get(player.id) : null;
  const unranked = `${NO_VALUE}<span class="sr-only"> not ranked yet</span>`;
  const hasGames = !!entry && entry.games > 0;
  const rows = [
    statRowHtml("Games", entry ? formatCount(entry.games) : NO_VALUE),
    statRowHtml("APPG", entry && entry.appg !== null ? formatDecimal(entry.appg) : unranked),
    statRowHtml("Avg cups", hasGames ? formatDecimal(entry.avg_cups) : NO_VALUE),
    statRowHtml("Min cups", entry && entry.min_cups !== null ? formatCount(entry.min_cups) : NO_VALUE),
    statRowHtml("Max cups", entry && entry.max_cups !== null ? formatCount(entry.max_cups) : NO_VALUE),
    statRowHtml("Partners", entry ? formatCount(entry.distinct_partners) : NO_VALUE),
  ];
  return `
    <div class="stat-card">
      <h4 class="stat-card-name">${playerNameHtml(player.name)}</h4>
      <dl>${rows.join("")}</dl>
    </div>`;
}

function statsNoteHtml() {
  const st = shuffledState.stats;
  if (st.status === "idle") return '<p class="stats-note">Loading stats&hellip;</p>';
  if (st.status === "error") {
    const text =
      st.list.length > 0
        ? "Could not refresh stats; showing the last numbers we got."
        : "Stats are unavailable right now.";
    return `<p class="stats-note stats-note-error">${text}</p>`;
  }
  return "";
}

function shuffledTileHtml(matchup, index, heatNumber, slotLabel) {
  const table = tableOf(matchup, index);
  const left = resolveTeamPlayers(matchup.team1_name, matchup.team1_player_ids);
  const right = resolveTeamPlayers(matchup.team2_name, matchup.team2_player_ids);
  const key = `s~${heatNumber}~${table}`;
  const recordedClass = matchup.recorded ? "matchup-recorded" : "matchup-pending";
  const winnerClass =
    matchup.winner === matchup.team1_name
      ? "winner-left"
      : matchup.winner === matchup.team2_name
        ? "winner-right"
        : "";
  const scoreText = matchup.recorded
    ? `<span class="matchup-score">${matchup.team1_score} – ${matchup.team2_score}</span>`
    : '<span class="matchup-score pending">Not scored</span>';
  // Phrasing content only inside the <button>, hence the spans.
  const side = (players, sideClass) => `
        <span class="matchup-team ${sideClass}">
          <span class="tile-players">${playerNamesHtml(
            players.map((p) => p.name),
            "tile-player",
          )}</span>
        </span>`;
  const controls = panelId("tile", index);
  const safeKey = escapeHtml(key);
  const card = `
    <div class="matchup-card shuffled-tile ${recordedClass} ${winnerClass}"
      data-expanded="false" data-matchup-key="${safeKey}">
      <button type="button" class="matchup-toggle tile-main" aria-expanded="false"
        aria-controls="${controls}" data-matchup-key="${safeKey}">${side(left, "red-side")}
        <span class="matchup-center">
          <span class="tile-table">Table ${table}</span>
          <span class="matchup-vs">VS</span>
          ${scoreText}
        </span>${side(right, "blue-side")}
      </button>
      <div class="matchup-panel tile-stats" id="${controls}">
        ${statsNoteHtml()}
        <div class="tile-stats-grid">
          <div class="tile-stats-col">${left.map(playerStatCardHtml).join("")}</div>
          <div class="tile-stats-col">${right.map(playerStatCardHtml).join("")}</div>
        </div>
      </div>
    </div>`;
  if (!slotLabel) return card;
  const stage = slotLabel === "Final" ? "is-final" : "is-semi";
  return `
    <div class="bracket-slot ${stage}">
      <h3 class="bracket-label">${escapeHtml(slotLabel)}</h3>${card}
    </div>`;
}

function renderShuffledSittingOut(heatInfo) {
  const section = document.getElementById("heat-sitting-out");
  const list = document.getElementById("heat-sitting-out-list");
  if (!section || !list) return;
  const names = heatInfo.teams_sitting_out || [];
  if (names.length === 0) {
    section.classList.add("hidden");
    setHtmlIfChanged(list, "");
    return;
  }
  section.classList.remove("hidden");
  setHtmlIfChanged(list, names.map((n) => `<li>${playerNameHtml(n)}</li>`).join(""));
}

function renderShuffledHeat(heatInfo) {
  shuffledState.heatInfo = heatInfo;
  ensurePlayerStats();
  const container = document.getElementById("heat-matchups");
  const matchups = heatInfo.matchups || [];
  if (matchups.length === 0) {
    commitHeatHtml(
      container,
      '<p class="empty-msg">No teams drawn yet. At least 4 players must be in rotation.</p>',
    );
    renderShuffledSittingOut(heatInfo);
    return;
  }
  const isKnockout = isKnockoutPhase(heatInfo);
  const tiles = matchups
    .map((m, idx) =>
      shuffledTileHtml(m, idx, heatInfo.current_heat, isKnockout ? knockoutSlotLabel(heatInfo, m) : null),
    )
    .join("");
  const scored = matchups.filter((m) => m.recorded).length;
  const summary = `
    <div class="heat-summary">
      <span>${scored} / ${matchups.length} ${isKnockout ? "games" : "tables"} scored</span>
    </div>`;
  commitHeatHtml(container, tiles + summary);
  renderShuffledSittingOut(heatInfo);
}

// Stats arrived: names that could not be resolved from ids yet (History) and the
// tiles are redrawn from the cache.
function rerenderShuffledViews() {
  rerenderShuffledHeat();
  if (isShuffledMode() && Array.isArray(matchesCache) && matchesCache.length > 0) {
    renderMatches(matchesCache);
  }
}

// Stats arrived (or the roster changed): redraw the current tiles from cache.
function rerenderShuffledHeat() {
  const info = shuffledState.heatInfo;
  if (!info || info.mode !== MODE_SHUFFLED || !isShuffledMode()) return;
  renderShuffledHeat(info);
  renderNextHeat(info);
  renderVotePanel(info);
  applyTeamHighlight();
}

// ── Next heat forecast (both modes) ──────────────────────────────────

function nextTeamHtml(matchupTeamName, playerIds, isShuffled) {
  if (!isShuffled) {
    return `<span class="next-team" data-team="${escapeHtml(matchupTeamName)}">${escapeHtml(
      matchupTeamName,
    )}</span>`;
  }
  const names = teamPlayerNames(matchupTeamName, playerIds);
  return `<span class="next-team">${playerNamesHtml(names)}</span>`;
}

function renderNextHeat(heatInfo) {
  const section = document.getElementById("heat-next");
  const list = document.getElementById("heat-next-matchups");
  const sittingEl = document.getElementById("heat-next-sitting-out");
  if (!section || !list || !sittingEl) return;

  const next = heatInfo.next_matchups || [];
  const isKnockout = isKnockoutPhase(heatInfo);
  // Fixed-mode knockout phases carry no forecast; the shuffled bracket announces
  // the semi-final still waiting for a table.
  const isFixedKnockout = (heatInfo.phase || "regular") !== "regular" && !isKnockout;
  if (isFixedKnockout || next.length === 0) {
    section.classList.add("hidden");
    setHtmlIfChanged(list, "");
    return;
  }
  section.classList.remove("hidden");
  setTextIfChanged(document.getElementById("heat-next-title"), isKnockout ? upNextTitle(heatInfo) : "Next heat");
  document.getElementById("heat-next-flag").classList.toggle("hidden", isKnockout);
  section.classList.toggle("is-bracket", isKnockout);
  const isShuffled = heatInfo.mode === MODE_SHUFFLED;
  const items = next
    .map(
      (m, idx) => `
      <li class="next-tile">
        <span class="next-table">${
          isKnockout
            ? escapeHtml(knockoutSlotLabel(heatInfo, m, heatInfo.next_knockout_round ?? null) || "Next")
            : `Table ${tableOf(m, idx)}`
        }</span>
        <span class="next-teams">${nextTeamHtml(m.team1_name, m.team1_player_ids, isShuffled)}
          <span class="next-vs">vs</span>
          ${nextTeamHtml(m.team2_name, m.team2_player_ids, isShuffled)}</span>
      </li>`,
    )
    .join("");
  setHtmlIfChanged(list, items);

  const sitting = heatInfo.next_sitting_out || [];
  if (sitting.length === 0) {
    sittingEl.classList.add("hidden");
    setHtmlIfChanged(sittingEl, "");
    return;
  }
  sittingEl.classList.remove("hidden");
  const named = sitting
    .map((n) =>
      isShuffled
        ? playerNameHtml(n)
        : `<span class="next-team" data-team="${escapeHtml(n)}">${escapeHtml(n)}</span>`,
    )
    .join(", ");
  setHtmlIfChanged(sittingEl, `Sitting out: ${named}`);
}

// ── Register Score (shuffled) ────────────────────────────────────────

function setRegisterError(message) {
  const el = document.getElementById("register-error");
  if (!el) return;
  el.textContent = message || "";
  el.classList.toggle("hidden", !message);
}

function renderTablePicker(matchups) {
  const box = document.getElementById("table-picker-options");
  if (!box) return;
  const entries = matchups.map((m, idx) => ({ m, table: tableOf(m, idx) }));
  const signature = JSON.stringify([
    shuffledState.registerHeat,
    highlightedPlayer,
    entries.map(({ m, table }) => [table, m.recorded, m.team1_name, m.team2_name]),
  ]);
  if (signature !== shuffledState.pickerSignature) {
    shuffledState.pickerSignature = signature;
    if (entries.length === 0) {
      box.innerHTML = '<p class="muted">No tables yet. At least 4 players must be in rotation.</p>';
    } else {
      box.innerHTML = entries
        .map(({ m, table }) => {
          const mine = !m.recorded && matchupHasPlayer(m, highlightedPlayer);
          const meta = m.recorded ? "Scored" : mine ? "You play here" : "";
          return `
        <label class="table-option${m.recorded ? " is-scored" : ""}">
          <input type="radio" name="table_pick" value="${table}"${m.recorded ? " disabled" : ""} />
          <span class="table-option-name">Table ${table}</span>
          ${meta ? `<span class="table-option-meta">${meta}</span>` : ""}
        </label>`;
        })
        .join("");
    }
  }
  box.querySelectorAll('input[name="table_pick"]').forEach((input) => {
    input.checked = Number(input.value) === shuffledState.registerTable;
  });
}

function renderRegisterLineup() {
  const one = document.getElementById("team1_players");
  const two = document.getElementById("team2_players");
  if (!one || !two) return;
  const entries = (currentMatchups || []).map((m, idx) => ({ m, table: tableOf(m, idx) }));
  const picked = entries.find((e) => e.table === shuffledState.registerTable);
  if (!picked) {
    const hint = '<span class="muted">Pick a table above</span>';
    setHtmlIfChanged(one, hint);
    setHtmlIfChanged(two, hint);
    return;
  }
  const names = (teamName, ids) => playerNamesHtml(teamPlayerNames(teamName, ids));
  setHtmlIfChanged(one, names(picked.m.team1_name, picked.m.team1_player_ids));
  setHtmlIfChanged(two, names(picked.m.team2_name, picked.m.team2_player_ids));
}

// Called with every fresh HeatInfo while the Register tab is in use.
function syncRegisterShuffled(heatInfo) {
  const matchups = heatInfo.matchups || [];
  if (heatInfo.current_heat !== shuffledState.registerHeat) {
    shuffledState.registerHeat = heatInfo.current_heat;
    shuffledState.registerTable = null;
  }
  const open = matchups
    .map((m, idx) => ({ m, table: tableOf(m, idx) }))
    .filter((e) => !e.m.recorded);
  // A pick that was scored meanwhile (by someone else) is no longer valid.
  if (!open.some((e) => e.table === shuffledState.registerTable)) {
    shuffledState.registerTable = null;
  }
  if (shuffledState.registerTable === null) {
    const mine = open.find((e) => matchupHasPlayer(e.m, highlightedPlayer));
    if (mine) shuffledState.registerTable = mine.table;
    else if (open.length === 1) shuffledState.registerTable = open[0].table;
  }
  renderTablePicker(matchups);
  renderRegisterLineup();
  applyTeamHighlight();
}

(() => {
  const box = document.getElementById("table-picker-options");
  if (!box) return;
  box.addEventListener("change", (e) => {
    const input = e.target.closest('input[name="table_pick"]');
    if (!input) return;
    shuffledState.registerTable = Number(input.value);
    setRegisterError("");
    renderRegisterLineup();
    applyTeamHighlight();
  });
})();

async function submitShuffledMatch(form) {
  setRegisterError("");
  const entries = (currentMatchups || []).map((m, idx) => ({ m, table: tableOf(m, idx) }));
  const picked = entries.find((e) => e.table === shuffledState.registerTable);
  if (!picked) {
    setRegisterError("Pick a table first.");
    return;
  }
  if (picked.m.recorded) {
    setRegisterError(`Table ${picked.table} already has a score. Pick another table.`);
    return;
  }
  const team1Score = parseInt(form.team1_score.value, 10);
  const team2Score = parseInt(form.team2_score.value, 10);
  const isScoreValid = (n) =>
    Number.isInteger(n) && n >= 0 && (_lastMaxCups <= 0 || n <= _lastMaxCups);
  if (!isScoreValid(team1Score) || !isScoreValid(team2Score)) {
    setRegisterError(
      _lastMaxCups > 0
        ? `Scores must be whole numbers from 0 to ${_lastMaxCups}.`
        : "Scores must be whole numbers of 0 or more.",
    );
    return;
  }
  const body = {
    team1_name: picked.m.team1_name,
    team2_name: picked.m.team2_name,
    team1_score: team1Score,
    team2_score: team2Score,
    heat: shuffledState.registerHeat ?? (parseInt(form.heat.value, 10) || 1),
    table: picked.table,
    team1_player_ids: picked.m.team1_player_ids || [],
    team2_player_ids: picked.m.team2_player_ids || [],
  };

  const submitBtn = document.getElementById("match-submit");
  if (submitBtn) submitBtn.disabled = true;
  try {
    let resp;
    try {
      resp = await fetch(API_BASE_URL + "/matches", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (err) {
      console.warn("Score submit failed:", err);
      setRegisterError("Could not reach the server. Check your connection and try again.");
      return;
    }
    if (!resp.ok) {
      // Verbatim: the server's wording is the explanation.
      setRegisterError(await readErrorMessage(resp));
      return;
    }
    form.reset();
    shuffledState.registerTable = null;
    shuffledState.pickerSignature = "";
    loadCurrentHeat();
    showScoreAnimation(body.team1_name, team1Score, body.team2_name, team2Score, {
      isPerPlayer: true,
    });
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

// ── Scoreboard (shuffled) ────────────────────────────────────────────

function renderAppgHint() {
  const el = document.getElementById("appg-hint");
  if (!el) return;
  const n = shuffledState.appgMinGames;
  el.textContent = Number.isInteger(n)
    ? `APPG is the average of a player's points per game (cups hit, +1 for a win, −1 for a loss). It is ranked after ${n} ${n === 1 ? "game" : "games"}.`
    : "";
}

async function loadPlayerLeaderboard() {
  const ok = await loadPlayerStats();
  if (!ok) {
    showError("Could not load leaderboard: " + shuffledState.stats.error);
    return;
  }
  renderPlayerLeaderboard();
}

function playerLeaderboardRowHtml(entry, index) {
  const hasMedal = index < MEDALS.length && entry.active && entry.appg !== null;
  const rank = hasMedal ? MEDALS[index] : `${index + 1}.`;
  const appg =
    entry.appg === null
      ? '<span class="sr-only">not ranked yet</span>'
      : formatDecimal(entry.appg);
  const inactiveTag = entry.active ? "" : '<span class="inactive-tag">Inactive</span>';
  return `
    <tr${entry.active ? "" : ' class="is-inactive"'}>
      <td class="rank-cell">${rank}</td>
      <td class="player-cell">${playerNameHtml(entry.name)}${inactiveTag}</td>
      <td>${formatCount(entry.games)}</td>
      <td>${formatCount(entry.wins)}</td>
      <td>${formatCount(entry.losses)}</td>
      <td>${formatCount(entry.total_points)}</td>
      <td class="appg-cell">${appg}</td>
    </tr>`;
}

function renderPlayerLeaderboard() {
  const tbody = document.getElementById("player-leaderboard-body");
  if (!tbody) return;
  const list = shuffledState.stats.list;
  renderAppgHint();
  if (list.length === 0) {
    setHtmlIfChanged(tbody, '<tr><td colspan="7" class="empty-msg">No players yet</td></tr>');
    return;
  }
  setHtmlIfChanged(tbody, list.map(playerLeaderboardRowHtml).join(""));
  applyTeamHighlight();
}

// ── Match history (shuffled rows) ────────────────────────────────────

// A team cell: individually highlightable names when the match carries player
// ids (shuffled), the plain team name otherwise (fixed).
function historyTeamHtml(teamName, playerIds) {
  const ids = playerIds || [];
  if (ids.length === 0) return escapeHtml(teamName);
  return playerNamesHtml(teamPlayerNames(teamName, ids));
}

// ── "Playing as" line on the Players tab ─────────────────────────────

function updateSelfHint() {
  const el = document.getElementById("self-hint");
  if (!el) return;
  el.textContent = highlightedPlayer
    ? `You are ${highlightedPlayer}. Your name is highlighted across the app; untick it to clear.`
    : isShuffledMode()
      ? "Tick your name to highlight it across the app and to vote to start your heat."
      : "Tick your name to highlight it across the app.";
}

// Node tests load the pure helpers through here; browsers have no `module`.
if (typeof module !== "undefined") {
  module.exports = {
    escapeHtml,
    splitTeamName,
    nameForPlayerId,
    resolveTeamPlayers,
    teamPlayerNames,
    matchupHasPlayer,
    shuffledState,
  };
}
