# Beer Pong Tournament

A simple web app for tracking beer pong matches at a one-day tournament. Hosted on Azure, designed to be spun up quickly and torn down after the event.

## Architecture

```
┌─────────────┐       ┌──────────────────┐       ┌─────────────────┐
│  Frontend   │──────▶│  Backend API     │──────▶│  Cosmos DB      │
│  (SWA)      │       │  (Container App) │       │  (Serverless)   │
│  HTML/JS/CSS│       │  FastAPI/Python  │       │  NoSQL          │
└─────────────┘       └──────────────────┘       └─────────────────┘
```

**Monorepo layout:**

```
├── backend/         Python 3.12 FastAPI API (uv, basedpyright, pytest, just)
├── frontend/        Vanilla HTML/CSS/JS - 7 tabs (Next Heat, Scoreboard, Register Score, Teams, Matches, Rules, Admin)
├── infra/           Terraform (Azure resources: RG, Cosmos, ACR, Container App, SWA)
└── .github/workflows/
    ├── ci.yml       PR validation (ruff, basedpyright, pytest, terraform fmt + plan)
    ├── deploy.yml   Push-to-main deploy (tf apply -> build/push image -> update container app -> SWA deploy)
    └── destroy.yml  Manual teardown (tf destroy)
```

**Cosmos containers (all partitioned on `/tournamentId`):**

- `matches` - persisted match results
- `teams` - registered teams (`name`, `member_ids: list[str]` referencing `Player.id`)
- `players` - registered players (`name`, `team_id: str | None` back-reference to the team)
- `state` - runtime tournament state (current heat, stored matchups, timer, tables count, cooldown) and one small document per vote-to-start vote

The Team/Player relationship is dual-written: every DAL mutation that changes a team's roster updates both `Team.member_ids` AND `Player.team_id` in one logical operation. A player belongs to at most one team; a team may have 0-3 members. 0-member teams are legal but hidden from all public views (admin-only).

## Features

- **Next Heat** - shows the current heat number, countdown timer, and the generated matchups for this round (with live scores as they come in). Both modes also show a **Next heat** forecast labelled "subject to change". In Shuffled Teams mode there is one tile per table with all four player names and the sitting-out players; tapping a tile expands each player's games, APPG, avg/min/max cups and distinct partners (from `GET /leaderboard/players`). Shuffled Teams mode also has a **Vote to start** button above the matchups: it shows `x / required votes` and who has voted; players tick themselves on the Players tab first (otherwise the button says "You need to select yourself" and an Accept button takes them there), only players in the current heat can vote, and pressing again withdraws the vote. When the last table is scored the finished heat stays visible with a **Next heat in mm:ss** countdown (computed on the server clock, not the phone's) and voting is hidden until the heat advances. During the 1v1 knockout the tiles are headed SF1 / SF2 / Final (silver and gold), an **Up next** panel names the waiting semi-final, and a champion banner shows the single winner
- **Scoreboard** - live leaderboard sorted by wins desc, then total score desc. Team-highlight on the row you just scored for. Ties count as neither a win nor a loss. In Shuffled Teams mode it lists players instead (Games, W, L, Points, APPG; server order, APPG empty until the threshold, inactive players greyed) and never loads the team leaderboard
- **Register Score** - form to submit match results. Heat is server-locked to the current heat (the client's heat field is ignored on the backend). In Shuffled Teams mode you pick a table (pre-selected to the table of the player you selected on the Players tab), see the four names and enter both team scores; server errors are shown verbatim
- **Teams** (labelled **Players** in Shuffled Teams mode, where the teams view and Team column are hidden) - public list of registered teams with their members, plus a "Registered Players" sub-section showing every player alphabetically (by `localeCompare`, Danish-accent friendly). Each row has a local highlight checkbox: clicking a team highlights the team name only; clicking a player highlights both the player AND their team at equal intensity. Mutual-exclusion across team + player checkboxes. Highlight survives page reload via `localStorage` with self-healing (cleared if the cached name is no longer in the roster). In Shuffled Teams mode the list shows each player's in-rotation/inactive state and ticking your own name ("select yourself") highlights it in the heat tiles, forecast, scoreboard and history
- **Matches** - full match history (Shuffled Teams rows read "A & B vs C & D" with heat and table)
- **Rules** - beer-pong rules (setup, gameplay, re-racks, island, fouls, tournament format, knockout). Mode-aware: Fixed Teams keeps the team wording and the admin-driven breaks; Shuffled Teams describes shuffled teams, sitting out, APPG ranking, the vote-to-start break and a short 1v1 knockout section
- **Admin** - PIN-gated panel for:
  - **Tournament Mode** - a Fixed Teams / Shuffled Teams switch. Pressing it opens a confirmation modal (matches and heat progress are wiped, settings reset to the target mode's defaults); Accept appears after a 5-second countdown and the admin PIN must be entered again before the switch is sent. Other devices pick the new mode up through polling. Shuffled mode hides Create Team, Manage Teams, Assign Team and the wrap-up checkbox.
  - **Start Knockout** and **Setup Next Heat** answer a 400 "changed while this was being applied" (a score or another admin action landed at the same moment) by refreshing the page and asking for a retry
  - Shuffled mode only: **Start Knockout** shows the server's reason when the knockout cannot start (fewer than 4 players with an APPG) and its warning, if any, when game counts differ (also repeated in the confirmation); the bracket then runs as 1v1 heats and the same Vote to start applies
  - Shuffled mode only: **Reshuffle teams** (disabled once any score is registered for the heat) and per-player active/inactive toggles in Heat Management
  - **Team Roster Upload** - upload a CSV on tournament day to replace the roster. Two-step dry-run preview -> Confirm flow. On confirm, wipes teams + players + matches + heat state, then recreates from the CSV. 256 KiB cap. All-or-nothing validation (malformed file -> 400 with per-row errors, upload aborted).
  - Heat management: set/advance heat, start heat timer, "Last heat" prioritisation checkbox
  - Game Settings: match duration (integer minutes), tables, max cups, and in Shuffled mode the APPG threshold and vote threshold (%). Values are read from the server (no client-side defaults); inline validation per field
  - Create Team: empty team (name only) — useful for late-arriving teams
  - Add Player: single player (name only) — useful for late walk-ins
  - Manage Teams: list + delete (detaches players, players survive as Unassigned)
  - Manage Players: list with team column, "Assign Team" modal to move a player (including to/from Unassigned), delete
  - Reset: wipe all matches

Automatic team-name normalisation (trim + title-case) prevents duplicates. Same for player names.

## Matchmaking

Round-robin via the circle method:

- **Cycle 1** pairs teams alphabetically (circle-method rotation)
- **Cycle 2+** seeds by current standings (wins, then score)
- If no clean circle-method round fits (every pair unplayed), falls back to greedy pairing of the remaining pairs

The `state` Cosmos container persists the current heat, stored matchups, timer state, and tables count across restarts.

## Local Development

### Backend

```bash
cd backend
just install        # uv sync
just run            # uvicorn on :8000 (auto-reload)
just test           # pytest (430 tests)
just typecheck      # basedpyright (standard mode, not strict)
just lint           # ruff
just check          # lint + typecheck + test
just fmt            # ruff format
```

Copy `.env_example` to `.env` and fill in Cosmos DB values for production-like testing. If you leave them empty, the API auto-falls-back to a local SQLite file (`beerpong_local.db`) via the `SqliteContainer` drop-in - works identically to Cosmos for all API operations (its statements run behind one lock, because the API's thread pool shares a single connection).

### Frontend

```bash
cd frontend
# Serve with any static file server, e.g.:
python -m http.server 3000
```

Open `http://localhost:3000`. By default, `config.js` points the API URL to `http://localhost:8000`.

#### Frontend tests

The pure helpers (HTML escaping, team-member resolution, heat-flow clock/countdown/vote/knockout logic) have unit tests that use only Node's built-in test runner - no npm install, no `package.json`. Node 22 or newer is required, because the quoted glob form `node --test "tests/*.test.js"` is only expanded by Node itself from v21 on (22 is the first LTS with it).

```bash
cd frontend
just test                       # or: node --test "tests/*.test.js"
```

The browser scripts are plain `<script>` files; the helpers are exposed to the tests through a guarded `module.exports` at the bottom of `shuffled.js` and `heatflow.js` (a no-op in the browser), and `tests/support/browserGlobals.js` supplies the few globals they read. CI does not run these tests yet.

## Deployment

### Prerequisites

1. **Azure subscription** with an App Registration configured for [GitHub Actions OIDC](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-create-trust)
2. **Federated credentials** for subjects:
   - `repo:EmilHaldan/BeerPongTournament:ref:refs/heads/main` (deploy)
   - `repo:EmilHaldan/BeerPongTournament:pull_request` (CI plan)
3. **Terraform remote state** storage account (`tfstatebeerpong` by default, configured in `infra/versions.tf`)

### Required GitHub Secrets

| Secret | Description |
|---|---|
| `AZURE_CLIENT_ID` | App registration client ID |
| `AZURE_TENANT_ID` | Entra tenant ID |
| `AZURE_SUBSCRIPTION_ID` | Azure subscription ID |
| `ADMIN_TOKEN` | Token for admin API endpoints (doubles as the admin PIN in the frontend) |

### Deploy

Push to `main` or trigger the **Deploy** workflow manually. The workflow:

1. Runs `terraform apply` - provisions RG, Cosmos account + 4 containers (`matches`, `teams`, `players`, `state`), ACR, Log Analytics, Container App Environment + Container App (with user-assigned managed identity for ACR pull), and a Static Web App.
2. Builds and pushes the backend Docker image to ACR.
3. Updates the Container App to the new image via `az containerapp update` (Terraform explicitly `ignore_changes = [image]` so the two don't fight).
4. Writes `config.js` with the backend URL and deploys the frontend to Azure Static Web Apps.

### Teardown

Run the **Destroy Infrastructure** workflow (Actions -> Destroy Infrastructure -> Run workflow). This runs `terraform destroy` and removes all Azure resources.

## API Reference

All admin-protected endpoints require an `X-Admin-Token` header matching the `ADMIN_TOKEN` env var. Non-admin endpoints are public. All admin endpoints return 403 for a missing or wrong token (never 401 or 422).

### Health

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check |

### Matches

| Method | Endpoint | Description |
|---|---|---|
| GET | `/matches` | List all matches (newest first) |
| POST | `/matches` | Register a match result (heat is server-locked to current). Recording the Shuffled Final returns 201 even if the completing write lost a concurrent write: the next `GET /heat` freezes the tournament and sets `champion`, so `champion` can still be null in the heat info read right after the POST. Ties are rejected in every knockout phase |
| DELETE | `/matches/{match_id}` | Delete a match (admin). Inside a Shuffled knockout nothing is reopened (same as fixed mode): deleting the Final leaves the tournament `complete`, frozen, with no champion, and deleting a semi-final after the bracket moved on blocks the Final. Roll back with `POST /heat/set` (it deletes the knockout matches and reopens the regular phase), then replay |

### Leaderboard

| Method | Endpoint | Description |
|---|---|---|
| GET | `/leaderboard` | Leaderboard sorted by wins desc, then total score desc |
| GET | `/leaderboard/players` | Per-player leaderboard (shuffled mode): ranked by average points per game (APPG, `null` until `appg_min_games` games), then total points; includes inactive players |

### Teams

| Method | Endpoint | Description |
|---|---|---|
| GET | `/teams` | List all registered teams (includes 0-member teams; frontend filters for public views) |
| GET | `/teams/names` | Sorted list of team names (for dropdowns) |
| POST | `/teams` | Create a team (admin). Body: `{name, member_ids: list[str]}` — `member_ids` may be empty |
| DELETE | `/teams/{team_id}` | Delete a team (admin). Detaches attached players (sets their `team_id` to null); players survive |

### Players

| Method | Endpoint | Description |
|---|---|---|
| GET | `/players` | List all registered players |
| POST | `/players` | Create a player (admin). New players are Unassigned (`team_id = null`) |
| DELETE | `/players/{player_id}` | Delete a player (admin). Detaches from their team first (removes the id from the team's `member_ids`) |
| POST | `/players/{player_id}/team` | Move a player to a team (admin). Body: `{team_id: str \| null}`. `null` unassigns |
| POST | `/players/{player_id}/active` | Enable or disable a player (admin). Body: `{active: bool}`. Inactive players stay in the history and the scoreboard (greyed) but are never scheduled. An active player who joins or is re-enabled after the current heat was drawn is listed under "sitting out" for the current heat and joins the usual fewest-games-first rule for the next one |

### Admin roster upload

| Method | Endpoint | Description |
|---|---|---|
| POST | `/admin/teams/upload-csv` | Upload a CSV roster (admin). `multipart/form-data` with `file` field; optional `?dry_run=true` returns the preview without mutating. 256 KiB cap (413 on exceed). Strict all-or-nothing validation (400 with per-row errors on any malformed content). On live run, wipes teams + players + matches + heat/tournament state before creating the new roster |

### Heat

| Method | Endpoint | Description |
|---|---|---|
| GET | `/heat` | Current heat info (number, matchups, timer, tables). Shuffled mode also returns `cooldown_ends_at`, `votes` and `votes_required`, the knockout start gate (`knockout_allowed`, `knockout_blocked_reason`, `knockout_warning`), the seeded players (`knockout_seeds` names, `knockout_seed_player_ids`) and the `champion` / `champion_player_id` once the phase is `complete`, the bracket labels `knockout_round` (the current heat's round: `sf1`, `sf2`, `sf` for both semi-finals in one shared heat with two or more tables, `final`; `final` stays through `complete`; null in the regular phase and in fixed mode) and `next_knockout_round` (what `next_matchups` holds during a bracket: `sf2` while it waits for its own heat on one table, else null; in the regular phase `next_matchups` is the forecast), and a poll after the finished heat's cooldown has passed advances the heat (once, however many clients poll, and only while the heat is still fully scored: deleting or resetting a score cancels the cooldown). A poll also starts a cooldown that a finished heat is missing (except on a heat an admin chose with `POST /heat/set`) and drops one whose scores are gone |
| POST | `/heat/reshuffle` | Redraw every table of the current shuffled heat (admin). 400 outside shuffled mode; 409 once any score is recorded for the heat; 503 (retry) if the write kept losing a concurrent write. Clears the votes (the seated players changed) |
| POST | `/heat/vote` | Vote to start the current heat (public, shuffled mode only). Body: `{player_id: str, vote: bool}`; `vote: false` withdraws. 400 if not shuffled mode, the player is not in the current heat, the tournament is `complete`, or the heat is cooling down; 404 for an unknown player. Reaching `votes_required` starts the heat timer; later votes are ignored. 503 (retry) if the timer write kept losing a concurrent write; the vote itself is kept |
| POST | `/heat/start-next` | Advance to the next heat (admin). In a knockout it advances the bracket (SF1 -> SF2 -> Final on one table, both SFs -> Final on two or more); 400 until the current heat's games are recorded. 503 (retry) if the state write kept losing a concurrent write |
| POST | `/heat/set` | Set the heat to a specific value (admin). Setting a heat out of a knockout phase rolls the tournament back to the regular phase (knockout matches are deleted, the freeze is released). 503 (retry) if the state write kept losing a concurrent write |
| POST | `/heat/start-timer` | Start the heat countdown timer (admin). 503 (retry) if the write kept losing a concurrent write |
| POST | `/heat/timer-duration` | Update match duration in seconds (admin) |
| POST | `/heat/tables` | Update the number of tables (admin) |
| POST | `/heat/appg-min-games` | Games a player needs before an APPG is shown (admin, shuffled mode). Body: `{count: int >= 1}` |
| POST | `/heat/vote-threshold` | Share of the seated players that must vote to start a heat (admin, shuffled mode). Body: `{pct: 1-100}` |

### Admin

| Method | Endpoint | Description |
|---|---|---|
| POST | `/admin/start-knockout` | Start the knockout (admin). Fixed mode: top-4 teams, every team must have played the same number of matches. Shuffled mode: 1v1 among the top 4 active players with an APPG (ranking order; SF1 = seed 1 vs 4, SF2 = seed 2 vs 3, single games, then a single Final). 400 with the reason when fewer than 4 players qualify or the knockout already started; unequal game counts only show a `knockout_warning`. With one table the semi-finals are two heats in sequence, with two or more tables they share one heat. Bracket heats are numbered above every recorded match's heat, so regular matches left at later heat numbers (after a `POST /heat/set` rewind) never clash with the bracket. A score recorded while the start is being applied makes it 400 (reload and retry); 503 (retry) if the state write kept losing a concurrent write. Recording the Final freezes the tournament and sets `champion` |
| POST | `/admin/mode` | Switch between `fixed` and `shuffled` mode (admin). Wipes every match and all heat state, keeps players and fixed teams, resets ALL settings to the target mode's defaults (Shuffled: 1 table, 10 min, 6 cups, APPG 3, vote 50 %; Fixed: 3 tables). Unknown mode -> 400 |
| POST | `/admin/verify` | Verify the admin token without doing anything |
| POST | `/admin/reset` | Delete all matches (admin) |

## Tournament-day flow

1. Admin logs into the Admin tab with the PIN (`ADMIN_TOKEN` value).
2. Admin uploads the roster CSV (`team_name,member1,member2[,member3]` per row) via **Team Roster Upload**. Click "Upload and preview" for a dry-run; review the preview; click "Confirm replacement" to wipe the DB and materialise the new roster.
3. Late walk-ins: create a new empty team via **Create Team**, add the player(s) via **Add Player**, then use the **Assign Team** modal on Manage Players to link them.
4. Matches get registered via the Register Score tab. Heat is server-locked to the current heat.
5. Heat advances manually via **Setup Next Heat** (optionally with the "Last heat" checkbox to prioritise under-played teams). In Shuffled mode the heat also advances by itself 60 seconds after the last table is scored (the next poll of `GET /heat` does it), and the players in a heat can vote to start its timer; the admin overrides still work.
6. Knockout: in Shuffled mode **Start knockout** seeds the top 4 players by APPG into 1v1 semi-finals (no equal-games rule; `knockout_warning` flags unequal game counts). The knockout is admin-driven: record each game, then **Setup Next Heat** moves SF1 -> SF2 (one table) -> Final; players still vote to start each heat's timer (both players of a 1v1 heat). Recording the Final freezes the tournament and names the champion.

Full OpenAPI docs available at `{backend_url}/docs` after deployment.

## Cost

All resources use serverless/free tiers. Estimated cost for a 1-day event: **< $2**.

- Cosmos DB (serverless): pay-per-request, negligible at event scale
- Container App: scale-to-zero, billed only while handling requests
- Static Web App: free tier
- Container Registry (Basic): ~$0.17/day
- Log Analytics: 30-day retention, minimal ingestion
