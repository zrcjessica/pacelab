# PACELAB

Local AI-powered running coach. Connects to Garmin Connect, pulls your running history, and lets you analyze training and modify your plan through a Claude-powered chat interface.

![PACELAB dashboard — Overview tab showing the daily brief, upcoming races, training stats, and weekly volume](pacelab_home.png)

## Prerequisites

- [uv](https://docs.astral.sh/uv/) (`brew install uv`) — manages Python + dependencies
- A Garmin Connect account with synced running activities
- An [Anthropic API key](https://console.anthropic.com/settings/keys) — Coach Chat calls the Anthropic API directly
- A modern browser

## Install

```bash
cd pacelab
uv sync
```

`uv sync` will install a compatible Python (3.10+) if needed and create a local `.venv/` with all dependencies.

## Run the backend

```bash
uv run server.py
```

On first run, you'll be prompted for your Garmin email and password. If your account has MFA, you'll be asked for the code. The session token is saved to `~/.pacelab_token/` so subsequent runs don't need credentials.

The server listens on `http://localhost:8080`.

Endpoints (main ones):
- `GET /status` — auth + athlete name
- `GET /activities?limit=200&days=90` — normalized running activities
- `GET /activity/<id>` — detailed lap/split data
- `GET /wellness?days=7` — sleep / HRV / training-readiness summary (powers the daily brief)
- `GET /sleep?days=60` — normalized daily sleep summaries, including resting heart rate (powers the Heart Rate tab's resting-HR trend)

## Run the frontend

The frontend is a single static file. The simplest path:

```bash
# Option A: open the file directly
open index.html

# Option B: serve it (avoids any local-file quirks)
uv run python -m http.server 5173
# then visit http://localhost:5173/index.html
```

The frontend talks to the backend at `http://localhost:8080`. If the backend isn't running, the UI shows a `backend offline` state and falls back to cached data from your last session.

## Dashboard

The analytics tabs summarize your training:

- **Pace** — weekly average pace trend (distance-weighted, lower is faster).
- **Heart Rate**
  - *Weekly average heart rate* — unweighted mean of each run's average HR per ISO week, with a baseline line; weeks more than 5 bpm above baseline are flagged below as a possible overtraining signal.
  - *Resting heart rate* — daily resting HR from Garmin sleep data (up to the last 60 days, via `GET /sleep`), independent of training HR. A sustained upward drift can indicate incomplete recovery or oncoming illness.
  - *Elevated-HR weeks* — table of the flagged weeks.
- **Best Times** — fastest run within ±5% of each standard race distance, with an equivalent-time estimate.

## Coach Chat

Coach Chat is powered by the Anthropic API. Billing comes from your Anthropic account.

Setup:

1. Create an API key at https://console.anthropic.com/settings/keys.

2. Put it in a `.env` file at the project root (gitignored):
   ```bash
   echo 'ANTHROPIC_API_KEY=sk-ant-...' > .env
   ```

3. Start the backend (`uv run server.py`) and open the frontend.

4. Open the **Coach Chat** tab, pick a model (Sonnet / Opus / Haiku) from the dropdown, and either click a quick prompt or type your own question. The aliases map to Claude Opus 4.7, Claude Sonnet 4.6, and Claude Haiku 4.5.

Each message includes a JSON summary of your last 90 days of runs plus lifetime stats. If Claude generates a multi-week training plan, the frontend captures it and includes it in future context so the coach can refine it across conversations.

## Notes on credentials & privacy

- Garmin credentials are entered locally on first run and exchanged for a session token saved at `~/.pacelab_token/`. They are never logged or transmitted anywhere except Garmin's own servers.
- Coach Chat traffic goes from the frontend → local backend → Anthropic API. Your `ANTHROPIC_API_KEY` is read from `.env` (gitignored) at server startup and used only to authenticate API calls.
- All Garmin communication goes through the local Python server. The frontend never talks to Garmin directly.

## Where to find Garmin credentials

If you can sign in at https://connect.garmin.com you already have an account — use the same email/password here. Account settings: https://www.garmin.com/account/.
