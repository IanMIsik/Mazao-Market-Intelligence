# GB Power Weekly / Mazao Energy Data Analytics

A FastAPI + Jinja2 (server-rendered, no frontend framework) app over a
local SQLite database, ingesting public GB electricity-market data
(Elexon Insights, NESO's Data Portal and Carbon Intensity API, LCCC's
CKAN portal, PV_Live, ENTSO-E/SEMO) and serving four pages:

- **GB Power Weekly** (`/gbpw`) — a weekly recap report, optionally with
  an AI-written narrative (see `ANTHROPIC_API_KEY` below).
- **BESS Analytics** (`/bess`) — battery participation in EAC auctions
  and the Balancing Mechanism.
- **Live Market** (`/live`) — today's generation mix, carbon intensity,
  GB power flow, and fundamentals, refreshed automatically every 5
  minutes.
- **PPA Tools** (`/ppa`, `/ppa/pricing`) — historical wind/solar capture
  price analysis, and an MVP PPA pricing engine for a hypothetical Solar
  project.

## Requirements

- Python **3.11+**
- No external services required to run it — SQLite is a plain file
  (`data/gbpw.db` by default), and every data source used by default is
  a public, no-key API. Two *optional* integrations need a key (below).

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate    # macOS/Linux

pip install -e ".[dev]"
```

This installs the `gbpw` console script (from `pyproject.toml`'s
`[project.scripts]`) along with `pytest` for the test suite. Without
`[dev]` you get the app's own runtime dependencies only.

If `gbpw: command not found` (its install location isn't always on
every shell's `PATH`, e.g. Git Bash on Windows even when the same
install works fine from PowerShell/cmd), run it as a module instead —
`python -m gbpw.cli ...` in place of `gbpw ...` everywhere below; both
invoke the exact same code.

## Optional environment variables

Neither is required to run the app — each just disables one feature
when unset (both fail soft, never crash the server):

| Variable | Enables | Without it |
|---|---|---|
| `ANTHROPIC_API_KEY` | AI-written headline/byline for GB Power Weekly | Falls back to `narrative_rules.py`'s rule-based narrative automatically |
| `ENTSOE_KEY` | Scheduled interconnector flows (ENTSO-E Transparency Platform) on Live Market | That series is simply not ingested |

There's no `.env` file mechanism in this project — set them as plain
environment variables in whatever shell/service starts the app.

## Running the server

```bash
gbpw serve --reload
```

Starts the dev server at `http://127.0.0.1:5000` (defaults; override
with `--host`/`--port`). `--reload` restarts on code changes and is
dev-only — omit it for anything else. On startup the app also launches a
background thread (`background_refresh.py`) that re-ingests BESS/Live
Market/PPA data every 5 minutes for as long as the process runs, so
those three pages populate themselves live once the server is up — no
manual ingest needed for them.

**GB Power Weekly is the one exception**: `/gbpw` shows *built reports*,
not live data, so it needs at least one report built before it has
anything to show:

```bash
gbpw run                       # ingest the most recently completed week + build it
# or, for a specific week:
gbpw ingest --week-ending 2026-09-13
gbpw build --week-ending 2026-09-13 --out out/gbpw-2026-09-13.html
gbpw publish --week-ending 2026-09-13
```

For a deep historical backfill (BESS Analytics/PPA Tools benefit from
more history than the default trailing window), the same `ingest`
command takes an arbitrarily large `--history-days`:

```bash
gbpw ingest --week-ending 2026-09-13 --history-days 3646   # ~10 years
```

This is chunked and resumable — `fetch_log` records every attempt, so
re-running the same command after a partial failure only retries what
didn't already succeed. See `gbpw <command> --help` or `src/gbpw/cli.py`'s
own module docstring for the full command reference (`ingest-eac`,
`ingest-bm`, `status`, `load-fuel-types`, etc.).

## Running the tests

```bash
python -m pytest
```

## Deployment

**Nothing in this repo currently deploys it anywhere** — this section is
a starting point, not documentation of an existing setup, and assumes a
single Linux host (a VPS or similar). Adjust for your actual target.

**Run exactly one server process.** The background-refresh thread starts
inside the app itself (`create_app()`), not as a separate worker — running
multiple `uvicorn` processes/workers would each spin up their own
independent 5-minute polling loop against the same external APIs and the
same SQLite file, multiplying external API load for no benefit (SQLite
doesn't parallelize writes anyway). If you outgrow a single process,
that means moving background_refresh out into its own scheduled job and
SQLite to a real server-based database first — not just adding workers.

A minimal shape:

```
Internet -> reverse proxy (nginx / Caddy, TLS termination) -> the app (single instance) -> SQLite file on disk
```

**Persist `data/` across deploys, however you run it.** `data/*.db*` is
gitignored on purpose (it's a local database file, not source) — a
fresh `git pull`, redeploy, or container rebuild must not wipe or
recreate this directory, or you lose all ingested history. Back it up
like you would any production database.

### Option A: Docker

```bash
docker compose up -d --build
```

`Dockerfile` + `docker-compose.yml` at the repo root build the app and
run it as one container, bind-mounting `./data` and `./out` from the
host (see the volume-mount comments in `docker-compose.yml`) so the
database persists across `docker compose down`/rebuilds exactly like it
would running the app directly. Set `ANTHROPIC_API_KEY`/`ENTSOE_KEY` in
the shell environment, or in an optional `.env` file next to
`docker-compose.yml` (that `.env` is Compose's own variable-substitution
file, not something the app itself reads — it's just how the variables
get into the container's environment here). Not built/run in this repo's
own CI, since there isn't one — verify locally with `docker compose up`
before relying on it.

Put a reverse proxy (nginx, Caddy, etc. — either on the host or as a
second Compose service) in front of it for TLS; don't expose the
container's port directly to the internet.

`deploy/setup.sh` automates this whole option end to end on a fresh
Ubuntu host (24.04/26.04 LTS, full or Minimal) — installs Docker,
clones/updates the repo, brings the app up via `docker-compose.yml`,
and configures the Nginx reverse proxy above. Idempotent, so re-running
it after a `git pull` rebuilds and restarts cleanly:

```bash
curl -fsSL https://raw.githubusercontent.com/IanMIsik/Mazao-Market-Intelligence/master/deploy/setup.sh | bash
```

### Option B: systemd, no container

Example unit (`/etc/systemd/system/gbpw.service`):

```ini
[Unit]
Description=GB Power Weekly / Mazao Energy Data Analytics
After=network.target

[Service]
User=gbpw
WorkingDirectory=/opt/gbpw
Environment=ANTHROPIC_API_KEY=...
Environment=ENTSOE_KEY=...
ExecStart=/opt/gbpw/.venv/bin/gbpw serve --host 127.0.0.1 --port 5000
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Then point a reverse proxy (nginx, Caddy, etc.) at `127.0.0.1:5000` for
TLS and the public domain — do not expose uvicorn directly to the
internet without one.

**Scheduled report builds**: the running web app does this itself — no
cron job needed. Its background refresh loop (`web/background_refresh.py`)
checks every cycle whether the most recently completed week's GB Power
Weekly report is published, and if not (from Monday 06:00 London time
onward) ingests the week, builds the report and publishes it. It is
level-triggered, so a server that was down on Monday catches up on its
next start; an incomplete week is retried hourly. Progress is logged as
`weekly report: ...` lines in the app's log (`docker compose logs gbpw`).

For a manual or one-off build, `gbpw run --week-ending <sunday>` then
`gbpw publish --week-ending <sunday>` (`run` only builds; `routes_gbpw.py`
skips any report with `published=0`). `scripts/run_weekly.ps1` is the
Windows/Task Scheduler equivalent for a non-server setup.

`deploy/weekly-cron.sh` is the older host-cron approach and is no longer
needed on the Docker deployment; if it was installed, remove it with
`crontab -l | grep -v gbpw-weekly-report | crontab -`.

## Sign-in and the Portfolio Risk KPI tool (`/risk`)

The market pages are public. The Portfolio Risk KPI tool (a separate app, the "UK Futures Analysis Tool"
project) is served at **`/risk/`** behind a real sign-in page (`/login`): accounts in this app's own SQLite
database (`users` table), scrypt-hashed passwords, server-side sessions behind a signed HttpOnly cookie (signed out after 60 minutes idle or 12 hours after signing in), rate-limited
failed logins, sign-out at `/logout`. Code: `web/auth.py`. Nginx asks `GET /auth/check` before serving anything
under `/risk/` (`deploy/nginx-risk.conf`); not signed in means a redirect to `/login`, and back after signing in.

There is no sign-up page: accounts are created by an administrator.

```bash
sudo docker compose exec gbpw gbpw create-user --email someone@example.com     # prompts for a password (min 10 chars); also resets one
echo 'a-long-password' | sudo docker compose exec -T gbpw gbpw create-user --email someone@example.com --password-stdin
sudo docker compose exec gbpw gbpw list-users
sudo docker compose exec gbpw gbpw delete-user --email someone@example.com     # their session stops working immediately
```

Both limits are settings: `SESSION_IDLE_MINUTES` (default 60) and `SESSION_MAX_HOURS` (default 12) in `.env`. Signing out ends the session on the server; changing a password or deleting a user signs that user out everywhere. The cookie-signing secret is
`SESSION_SECRET` if set, otherwise generated once into `data/.session_secret` (keep it out of git; it is ignored).

**Enable `/risk/` on the server** (after deploying this code and copying the KPI project to `~/risk-kpi`):

```bash
bash deploy/enable-risk.sh            # or: bash deploy/enable-risk.sh /path/to/UK-Futures-Analysis-Tool
```

It installs the Nginx rules, then builds and starts the `risk` container (compose profile `risk`, bound to
127.0.0.1:8020, data in `./risk-data`). Copy the collected `prices.db` into `./risk-data/` before first use:
collected prices cannot be rebuilt from the seed. After a deploy, restart it with
`sudo docker compose --profile risk up -d --build`.

## Alert emails

A watchdog thread (`web/alerts.py`) emails when something is wrong: the 5-minute refresh has not completed for
20 minutes (hung or failing), generation data is over 90 minutes old, last week's report is still unpublished 24 hours
after it was due, free disk is under 1.5 GB, the Portfolio Risk KPI container has not answered for 5 minutes, or the
KPI tool's daily forward-price collection had not finished by its own deadline (or is being rejected). One email when an issue starts, a reminder
every 6 hours while it lasts, and one "resolved" email. It runs in its own thread so it still fires when the refresh
itself is hung.

**Set it up (on the server).** Either edit the `.env` file by hand (`nano ~/Mazao-Market-Intelligence/.env`; `.env.example` lists every setting) and run `sudo docker compose --profile risk up -d`, or use the script below, which writes the same file for you:

```bash
cd ~/Mazao-Market-Intelligence && git pull && bash deploy/setup-alerts.sh
```

It asks for the recipient and your SMTP login (for Gmail: an App Password from
https://myaccount.google.com/apppasswords, with 2-step verification on), writes them to `.env`, restarts the app
and sends a test email. The password is typed hidden and never printed or committed. Check it again any time with
`sudo docker compose exec gbpw gbpw test-alert`. Unset means issues are only logged, not emailed.

It cannot report the whole server or the app container being down (it would be down too): add an outside uptime
monitor on the site URL for that.

## Site usage (owner only)

`web/usage.py` records, in the app's own SQLite database, how the site is used: page views (one per visitor per page
per 30 minutes; bots, static files and API calls are skipped), time on each page (`static/usage.js` reports the seconds
the tab was visible and active every 30 seconds), every sign-in and failed sign-in (with IP and browser), and the minutes
in which a signed-in user used the Portfolio Risk tool (its sign-in check passes through this app). A "visitor" is a keyed
hash of IP + browser + the day, so a day's visitors are counted but nobody is followed from one day to the next; page views
do not store the IP. Records are deleted after 90 days.

Two ways to see it, both private to you:

* **`/admin/usage`** (a "Usage" link appears in the top bar for you only): visitors, views, time spent, pages, signed-in
  users, recent sign-ins, failed attempts by address, who is on the site now. Only the accounts in `USAGE_VIEWER_EMAILS`
  (or, if unset, `ADMIN_EMAILS`) can open it. Another admin made on the Users page gets a 403. Your own visits are left out unless you tick "include".
* **A daily email** at about 07:30 London time with yesterday's numbers and the last 7 days, to `USAGE_REPORT_EMAIL_TO`,
  through the same `SMTP_*` settings as the alert emails. It is sent even on a day with no visitors, so no email means something is broken.

Settings go in `.env` (see `.env.example`): `USAGE_VIEWER_EMAILS`, `USAGE_REPORT_EMAIL_TO`, `USAGE_IGNORE_IPS` (your own address,
so testing the site is not counted), `USAGE_TRACKING=0` to switch recording off, `USAGE_RETENTION_DAYS`. Because this collects
visitor data, add it to your privacy notice (what is recorded, why, how long).
