# PACELAB — Claude Code Project Prompt

Build a local AI-powered running coach called **PACELAB** that connects to Garmin Connect, pulls my activity history, and lets me analyze my training and modify my plan through a chat interface powered by the Claude API.

---

## Project Overview

Two components:
1. **Python backend** (`server.py`) — authenticates with Garmin Connect, fetches activity data, serves it via a local REST API
2. **Frontend** (`index.html` or React app) — displays training charts, connects to the backend, and has a Claude-powered chat interface for on-demand coaching analysis

---

## Backend (`server.py`)

Use the `garminconnect` Python library (unofficial API) to authenticate and fetch data.

### Dependencies
```
garminconnect
flask
flask-cors
```

### Authentication
- Prompt for Garmin email and password on first run via CLI
- Handle MFA/2FA if Garmin prompts for it
- Save the session token to `~/.pacelab_token.json` so re-runs don't need credentials again
- On startup, try the saved token first; fall back to credential prompt if expired

### Endpoints

**`GET /activities?limit=100`**
- Fetch running activities only (filter by `activityType = running`)
- Return an array of normalized activity objects:
```json
{
  "date": "2025-03-15",
  "distance_km": 8.3,
  "avg_pace_min_km": 5.42,
  "avg_hr": 158,
  "max_hr": 172,
  "avg_cadence": 174,
  "duration_seconds": 2694,
  "title": "Morning Run",
  "activity_id": "12345678"
}
```
- `avg_pace_min_km` should be a decimal float (e.g. 5.5 = 5:30/km)
- Accept an optional `?days=90` query param to limit date range (default: all time)

**`GET /status`**
- Returns `{ "authenticated": true, "athlete_name": "Jessica" }`
- Used by the frontend to check if the server is running

**`GET /activity/:id`**
- Fetch detailed lap/split data for a single activity if available

### Error handling
- Return proper HTTP status codes and `{ "error": "message" }` JSON on failures
- Print clear startup messages so the user knows the server is running and authenticated

### Run instructions
```bash
pip install garminconnect flask flask-cors
python server.py
# Server runs on http://localhost:8080
```

---

## Frontend

A single-page app served from `index.html` (or a small React app with a dev server). It connects to the Python backend at `http://localhost:8080`.

### Views / Tabs

**1. Overview**
- Stats cards: total runs, total km, best pace, avg heart rate
- Weekly volume bar/line chart (km per week)
- Recent runs table (date, distance, pace, HR)

**2. Pace Trends**
- Line chart of weekly average pace over time (y-axis inverted — lower = faster)
- Scatter plot: pace vs distance for all runs
- Highlight personal best pace

**3. Heart Rate**
- Weekly average HR trend line
- HR over time — flag weeks where avg HR is elevated (potential overtraining signal)

**4. Coach Chat**
- Claude-powered chat interface
- On load, fetches all activities from the backend and holds them in memory as context
- Each message to Claude includes a JSON summary of the full activity history + recent runs
- Quick-prompt buttons: "Analyse my recent pace trends", "Build me a speed plan", "Am I overtraining?", "What's my biggest limiter?"
- Training plan state: if Claude generates a training plan in a message, store it and include it in subsequent system prompts so the coach can modify it

### Claude API integration
- Call `https://api.anthropic.com/v1/messages` directly from the frontend
- Model: `claude-sonnet-4-20250514`
- System prompt should include:
  - Role: elite running coach specializing in speed improvement
  - Full activity data summary (last 90 days + lifetime stats)
  - Current training plan if one exists
  - Instructions to be data-driven, cite specific numbers, and give actionable advice

### Design direction
- Dark theme — near-black background (`#0A0A0F`), dark card surfaces
- Electric lime accent color (`#E8FF47`) for key metrics and interactive elements
- Monospace font for pace/stats numbers
- Clean, data-dense layout — more sports analytics dashboard than consumer app
- Smooth loading states while fetching from the backend

---

## Context about the athlete

- Training for speed improvement in running (target: faster 5K and half marathon times)
- Uses a Garmin watch that syncs to Garmin Connect
- Familiar with structured training concepts (threshold runs, intervals, easy runs)
- Wants to be able to prompt the coach whenever she wants — not on a schedule

---

## File structure

```
pacelab/
├── server.py          # Python Garmin backend
├── requirements.txt   # garminconnect, flask, flask-cors
├── index.html         # Frontend (or)
├── src/
│   └── App.jsx        # React frontend
├── package.json       # If using React
└── README.md          # Setup instructions
```

---

## README should include

1. Prerequisites (Python 3.9+, pip, Node if using React)
2. Install steps
3. How to get a Garmin Connect account / where to find credentials
4. How to run the backend (`python server.py`)
5. How to run the frontend
6. How to use the Coach Chat tab
7. Note that credentials are stored locally only and never transmitted anywhere except Garmin's servers

---

## Key constraints

- Credentials must never be hardcoded or logged
- The Claude API key should be entered by the user in the frontend UI (stored in localStorage), not hardcoded
- All Garmin communication goes through the local Python server — the frontend never talks to Garmin directly
- The app should work offline (with cached data) if the Garmin server isn't running — show a clear "backend offline" state rather than crashing
