"""PACELAB backend — Garmin Connect bridge.

Authenticates with Garmin Connect, fetches running activities, and exposes
a small local REST API for the frontend.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import time

import anthropic
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, stream_with_context
from flask_cors import CORS

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

load_dotenv()

MODEL_ALIASES = {
    "opus": "claude-opus-4-7",
    "sonnet": "claude-sonnet-4-6",
    "haiku": "claude-haiku-4-5",
}

TOKEN_DIR = Path.home() / ".pacelab_token"
CHAT_DB_PATH = TOKEN_DIR / "chat.db"


# --- SQLite (conversation persistence) -------------------------------------

def _db() -> sqlite3.Connection:
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(CHAT_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_db() -> None:
    with _db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id              TEXT PRIMARY KEY,
                title           TEXT,
                created_at      TEXT,
                updated_at      TEXT,
                focus_runs      TEXT NOT NULL DEFAULT '[]',
                gpx_attachments TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS messages (
                conv_id     TEXT NOT NULL,
                idx         INTEGER NOT NULL,
                role        TEXT NOT NULL,
                content     TEXT NOT NULL,
                PRIMARY KEY (conv_id, idx),
                FOREIGN KEY (conv_id) REFERENCES conversations(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS app_state (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conv_id, idx);
            CREATE INDEX IF NOT EXISTS idx_conv_updated ON conversations(updated_at DESC);
            """
        )
        # Backfill the gpx_attachments column for pre-existing DBs. SQLite has
        # no `ADD COLUMN IF NOT EXISTS`, so we duplicate-detect via OperationalError.
        try:
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN gpx_attachments TEXT NOT NULL DEFAULT '[]'"
            )
        except sqlite3.OperationalError:
            pass


def _row_to_conv(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    msgs = conn.execute(
        "SELECT role, content FROM messages WHERE conv_id = ? ORDER BY idx ASC",
        (row["id"],),
    ).fetchall()
    try:
        focus_runs = json.loads(row["focus_runs"] or "[]")
    except (TypeError, ValueError):
        focus_runs = []
    raw_gpx = row["gpx_attachments"] if "gpx_attachments" in row.keys() else "[]"
    try:
        gpx_attachments = json.loads(raw_gpx or "[]")
    except (TypeError, ValueError):
        gpx_attachments = []
    return {
        "id": row["id"],
        "title": row["title"] or "",
        "created_at": row["created_at"] or "",
        "updated_at": row["updated_at"] or "",
        "messages": [{"role": m["role"], "content": m["content"]} for m in msgs],
        "focus_runs": focus_runs,
        "gpx_attachments": gpx_attachments,
    }


def _login_interactive() -> Garmin:
    """Prompt for credentials (and MFA if required), return a logged-in client."""
    print("\nGarmin Connect login required.")
    email = input("Email: ").strip()
    password = getpass.getpass("Password: ")

    client = Garmin(email=email, password=password, return_on_mfa=True)
    result = client.login()

    if isinstance(result, tuple) and result[0] == "needs_mfa":
        _, client_state = result
        mfa_code = input("MFA code: ").strip()
        client.resume_login(client_state, mfa_code)

    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    client.client.dump(str(TOKEN_DIR))
    print(f"Session token saved to {TOKEN_DIR}")
    return client


def _login_from_token() -> Garmin | None:
    """Try resuming with a saved token. Return None if no token / expired."""
    if not TOKEN_DIR.exists():
        return None
    try:
        client = Garmin()
        client.login(tokenstore=str(TOKEN_DIR))
        client.username  # touch a property to confirm session works
        return client
    except (GarminConnectAuthenticationError, FileNotFoundError, Exception) as exc:
        print(f"Saved token unusable ({exc!s}); falling back to credentials.")
        return None


def login() -> Garmin:
    client = _login_from_token()
    if client is None:
        client = _login_interactive()
    return client


def _pace_min_per_km(distance_m: float | None, duration_s: float | None) -> float | None:
    if not distance_m or not duration_s or distance_m <= 0:
        return None
    km = distance_m / 1000.0
    minutes = duration_s / 60.0
    return round(minutes / km, 3)


def _normalize_activity(a: dict) -> dict:
    distance_m = a.get("distance")
    duration_s = a.get("duration")
    start = a.get("startTimeLocal") or a.get("startTimeGMT") or ""
    date = start.split(" ")[0] if start else ""
    return {
        "activity_id": str(a.get("activityId", "")),
        "date": date,
        "start_time": start,
        "title": a.get("activityName") or "Run",
        "distance_km": round((distance_m or 0) / 1000.0, 3),
        "duration_seconds": int(duration_s or 0),
        "avg_pace_min_km": _pace_min_per_km(distance_m, duration_s),
        "avg_hr": a.get("averageHR"),
        "max_hr": a.get("maxHR"),
        "avg_cadence": a.get("averageRunningCadenceInStepsPerMinute"),
        "elevation_gain_m": a.get("elevationGain"),
    }


def _is_running(a: dict) -> bool:
    t = (a.get("activityType") or {}).get("typeKey", "")
    return "running" in (t or "").lower()


def _seconds_to_hours(seconds: float | int | None) -> float | None:
    if not seconds:
        return None
    return round(seconds / 3600.0, 2)


def _normalize_sleep(date: str, raw: dict | None) -> dict:
    """Pull the fields that matter for training context out of a raw sleep payload."""
    out: dict = {"date": date}
    if not raw:
        return out
    dto = raw.get("dailySleepDTO") or {}
    scores = dto.get("sleepScores") or {}

    def score(name: str) -> int | None:
        v = scores.get(name)
        if isinstance(v, dict):
            return v.get("value")
        return v

    out.update({
        "sleep_seconds": dto.get("sleepTimeSeconds"),
        "sleep_hours": _seconds_to_hours(dto.get("sleepTimeSeconds")),
        "deep_sleep_seconds": dto.get("deepSleepSeconds"),
        "light_sleep_seconds": dto.get("lightSleepSeconds"),
        "rem_sleep_seconds": dto.get("remSleepSeconds"),
        "awake_seconds": dto.get("awakeSleepSeconds"),
        "awake_count": dto.get("awakeCount"),
        "nap_seconds": dto.get("napTimeSeconds"),
        "sleep_start_local": dto.get("sleepStartTimestampLocal"),
        "sleep_end_local": dto.get("sleepEndTimestampLocal"),
        "sleep_need_actual_seconds": dto.get("sleepNeedActual"),
        "sleep_need_baseline_seconds": dto.get("sleepNeedBaseline"),
        "avg_respiration": dto.get("averageRespirationValue"),
        "avg_spo2": dto.get("averageSpO2Value"),
        "avg_overnight_hrv": raw.get("avgOvernightHrv"),
        "hrv_status_from_sleep": raw.get("hrvStatus"),
        "resting_heart_rate": raw.get("restingHeartRate") or dto.get("restingHeartRate"),
        "avg_stress": dto.get("avgSleepStress") or raw.get("avgSleepStress"),
        "body_battery_change": dto.get("bodyBatteryChange") or raw.get("bodyBatteryChange"),
        "sleep_score_overall": score("overall"),
        "sleep_score_quality": score("totalDuration") or score("duration"),
        "sleep_score_recovery": score("recovery"),
        "sleep_score_deep": score("deepPercentage") or score("deepSleep"),
        "sleep_score_rem": score("remPercentage") or score("remSleep"),
        "sleep_score_light": score("lightPercentage") or score("lightSleep"),
        "sleep_score_awake": score("awakeCount") or score("awakening"),
        "sleep_feedback": dto.get("sleepScoreFeedback") or dto.get("sleepScoreInsight"),
    })
    return out


def _normalize_hrv(date: str, raw: dict | None) -> dict:
    """Extract HRV summary + nightly readings spread from a raw HRV payload."""
    out: dict = {"date": date}
    if not raw:
        return out
    summary = raw.get("hrvSummary") or {}
    baseline = summary.get("baseline") or {}

    readings = raw.get("hrvReadings") or []
    values = [
        r.get("hrvValue")
        for r in readings
        if isinstance(r, dict) and isinstance(r.get("hrvValue"), (int, float))
    ]

    out.update({
        "hrv_last_night_avg": summary.get("lastNightAvg"),
        "hrv_last_night_5min_high": summary.get("lastNight5MinHigh"),
        "hrv_weekly_avg": summary.get("weeklyAvg"),
        "hrv_status": summary.get("status"),
        "hrv_feedback_phrase": summary.get("feedbackPhrase"),
        "hrv_baseline_low_upper": baseline.get("lowUpper"),
        "hrv_baseline_balanced_low": baseline.get("balancedLow"),
        "hrv_baseline_balanced_upper": baseline.get("balancedUpper"),
        "hrv_baseline_marker": baseline.get("markerValue"),
        "hrv_readings_count": len(readings),
        "hrv_readings_min": min(values) if values else None,
        "hrv_readings_max": max(values) if values else None,
    })
    return out


# --- Flask app -------------------------------------------------------------

app = Flask(__name__)
CORS(app)

garmin: Garmin | None = None


@app.get("/status")
def status():
    if garmin is None:
        return jsonify({"authenticated": False}), 503
    name = ""
    try:
        full = garmin.get_full_name()
        name = full or garmin.username or ""
    except Exception:
        name = garmin.username or ""
    return jsonify({"authenticated": True, "athlete_name": name})


@app.get("/activities")
def activities():
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503

    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200

    fetch_all = request.args.get("all", "").lower() in ("1", "true", "yes")

    days_arg = request.args.get("days")
    cutoff: datetime | None = None
    if days_arg:
        try:
            cutoff = datetime.now() - timedelta(days=int(days_arg))
        except ValueError:
            cutoff = None

    try:
        if fetch_all:
            raw: list[dict] = []
            chunk = 200
            start = 0
            while True:
                page = garmin.get_activities(start, chunk)
                if not page:
                    break
                raw.extend(page)
                if len(page) < chunk:
                    break
                start += chunk
        else:
            raw = garmin.get_activities(0, limit)
    except GarminConnectTooManyRequestsError:
        return jsonify({"error": "garmin rate-limited; try again later"}), 429
    except GarminConnectConnectionError as exc:
        return jsonify({"error": f"garmin connection failed: {exc}"}), 502
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    runs = [_normalize_activity(a) for a in raw if _is_running(a)]
    if cutoff is not None:
        def _after(item: dict) -> bool:
            try:
                return datetime.fromisoformat(item["date"]) >= cutoff
            except ValueError:
                return True
        runs = [r for r in runs if _after(r)]
    return jsonify(runs)


@app.post("/chat")
def chat():
    """Proxy a coach-chat turn to the Anthropic API, streaming via SSE.

    Request body:
        { "system": str, "model": "sonnet"|"opus"|"haiku",
          "messages": [{"role": "user"|"assistant", "content": str}, ...] }
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 500

    body = request.get_json(silent=True) or {}
    system = (body.get("system") or "").strip()
    messages = body.get("messages") or []
    if not messages or messages[-1].get("role") != "user":
        return jsonify({"error": "messages must end with a user turn"}), 400

    sdk_messages = [
        {"role": m["role"], "content": m.get("content", "")}
        for m in messages
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
    ]

    req_model = (body.get("model") or "").strip()
    alias = req_model if req_model in MODEL_ALIASES else os.environ.get("PACELAB_COACH_MODEL", "sonnet")
    model = MODEL_ALIASES.get(alias, MODEL_ALIASES["sonnet"])

    client = anthropic.Anthropic()

    def generate():
        yielded_any = False
        err_msg = None
        for attempt in range(3):
            try:
                with client.messages.stream(
                    model=model,
                    max_tokens=16000,
                    system=system or anthropic.NOT_GIVEN,
                    messages=sdk_messages,
                ) as stream:
                    for text in stream.text_stream:
                        if text:
                            yielded_any = True
                            yield "data: " + json.dumps({"text": text}) + "\n\n"
                err_msg = None
                break
            except anthropic.OverloadedError as exc:
                err_msg = f"{exc.status_code}: overloaded"
                # Only retry if we haven't streamed any text yet; otherwise the
                # client would see the partial response duplicated.
                if yielded_any or attempt == 2:
                    break
                time.sleep(2 ** attempt)
            except anthropic.APIStatusError as exc:
                err_msg = f"{exc.status_code}: {exc.message}"
                break
            except anthropic.APIConnectionError as exc:
                err_msg = f"connection error: {exc}"
                break
            except Exception as exc:
                err_msg = str(exc)
                break

        if err_msg:
            yield "data: " + json.dumps({"error": err_msg}) + "\n\n"
        yield "data: [DONE]\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _parse_days_arg(default: int = 7, cap: int = 30) -> int:
    try:
        return max(1, min(int(request.args.get("days", default)), cap))
    except ValueError:
        return default


def _date_range(days: int) -> list[str]:
    today = datetime.now().date()
    return [(today - timedelta(days=i)).isoformat() for i in range(days)]


@app.get("/sleep")
def sleep_route():
    """Last N days of normalized sleep summaries (most recent first)."""
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503
    days = _parse_days_arg(default=7, cap=60)
    out: list[dict] = []
    for d in _date_range(days):
        try:
            raw = garmin.get_sleep_data(d)
        except Exception:
            raw = None
        out.append(_normalize_sleep(d, raw))
    return jsonify({"days": out})


@app.get("/hrv")
def hrv_route():
    """Last N days of normalized HRV summaries (most recent first)."""
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503
    days = _parse_days_arg(default=7, cap=60)
    out: list[dict] = []
    for d in _date_range(days):
        try:
            raw = garmin.get_hrv_data(d)
        except Exception:
            raw = None
        out.append(_normalize_hrv(d, raw))
    return jsonify({"days": out})


@app.get("/wellness")
def wellness():
    """Return the last N days of sleep / HRV / training-readiness summaries.

    Powers the Overview tab's daily brief. Each per-day fetch is wrapped in its
    own try/except so a single missing day doesn't sink the whole response.
    """
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503

    days = _parse_days_arg(default=7, cap=30)
    today = datetime.now().date()
    out: list[dict] = []
    for d in _date_range(days):
        entry: dict = {"date": d}

        try:
            entry.update(_normalize_sleep(d, garmin.get_sleep_data(d)))
        except Exception:
            pass

        try:
            entry.update(_normalize_hrv(d, garmin.get_hrv_data(d)))
        except Exception:
            pass

        try:
            tr = garmin.get_training_readiness(d) or []
            if isinstance(tr, list) and tr:
                first = tr[0] or {}
                entry["training_readiness_score"] = first.get("score")
                entry["training_readiness_level"] = first.get("level")
                entry["training_readiness_feedback"] = first.get("feedbackShort") or first.get("feedbackLong")
        except Exception:
            pass

        out.append(entry)

    race_predictions: dict | None = None
    try:
        rp = garmin.get_race_predictions()
        if isinstance(rp, dict):
            race_predictions = {
                "time_5k": rp.get("time5K"),
                "time_10k": rp.get("time10K"),
                "time_half": rp.get("timeHalfMarathon"),
                "time_marathon": rp.get("timeMarathon"),
            }
    except Exception:
        race_predictions = None

    training_status: dict | None = None
    try:
        ts = garmin.get_training_status(today.isoformat()) or {}
        most = ts.get("mostRecentTrainingStatus") or {}
        dto_map = most.get("latestTrainingStatusData") or {}
        if dto_map:
            first_key = next(iter(dto_map))
            dto = dto_map[first_key] or {}
            training_status = {
                "status": dto.get("trainingStatus") or dto.get("trainingStatusFeedbackPhrase"),
                "load_balance": dto.get("loadTunnelMin"),
                "vo2_max": dto.get("vo2MaxValue"),
            }
    except Exception:
        training_status = None

    return jsonify({
        "days": out,
        "race_predictions": race_predictions,
        "training_status": training_status,
    })


# --- Conversation persistence endpoints ------------------------------------

@app.get("/conversations")
def conversations_list():
    """Return all stored conversations + the active conversation id."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at, focus_runs, gpx_attachments "
            "FROM conversations ORDER BY updated_at DESC"
        ).fetchall()
        convs = [_row_to_conv(conn, r) for r in rows]
        state = conn.execute(
            "SELECT value FROM app_state WHERE key = 'current_conv_id'"
        ).fetchone()
    return jsonify({
        "currentId": state["value"] if state else None,
        "conversations": convs,
    })


@app.put("/conversations/<conv_id>")
def conversation_upsert(conv_id: str):
    """Upsert one conversation. Body: { title, created_at, updated_at,
    messages: [{role, content}], focus_runs: [activity_id, ...],
    gpx_attachments: [{...}, ...] }."""
    body = request.get_json(silent=True) or {}
    title = (body.get("title") or "").strip()
    created_at = body.get("created_at") or datetime.utcnow().isoformat() + "Z"
    updated_at = body.get("updated_at") or datetime.utcnow().isoformat() + "Z"
    messages = body.get("messages") or []
    focus_runs = body.get("focus_runs") or []
    gpx_attachments = body.get("gpx_attachments") or []
    if not isinstance(messages, list) or not isinstance(focus_runs, list) or not isinstance(gpx_attachments, list):
        return jsonify({"error": "messages, focus_runs, gpx_attachments must be arrays"}), 400

    with _db() as conn:
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, focus_runs, gpx_attachments)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                updated_at = excluded.updated_at,
                focus_runs = excluded.focus_runs,
                gpx_attachments = excluded.gpx_attachments
            """,
            (conv_id, title, created_at, updated_at, json.dumps(focus_runs), json.dumps(gpx_attachments)),
        )
        conn.execute("DELETE FROM messages WHERE conv_id = ?", (conv_id,))
        conn.executemany(
            "INSERT INTO messages (conv_id, idx, role, content) VALUES (?, ?, ?, ?)",
            [
                (conv_id, i, m.get("role", ""), m.get("content", ""))
                for i, m in enumerate(messages)
                if isinstance(m, dict)
            ],
        )
    return jsonify({"ok": True})


@app.delete("/conversations/<conv_id>")
def conversation_delete(conv_id: str):
    with _db() as conn:
        conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
    return jsonify({"ok": True})


@app.put("/state")
def state_put():
    """Update app-wide state (currently just the active conversation id)."""
    body = request.get_json(silent=True) or {}
    if "currentId" in body:
        with _db() as conn:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES ('current_conv_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (body.get("currentId"),),
            )
    return jsonify({"ok": True})


@app.get("/coach_plan")
def coach_plan_get():
    """Return the most recently captured coach training plan + the
    conversation it was emitted in, so the brief generator can use it
    as personalization context."""
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM app_state WHERE key = 'coach_plan'"
        ).fetchone()
        if not row or not row["value"]:
            return jsonify({"plan": None, "conv": None})
        try:
            plan = json.loads(row["value"])
        except (TypeError, ValueError):
            return jsonify({"plan": None, "conv": None})
        conv = None
        conv_id = plan.get("conv_id")
        if conv_id:
            conv_row = conn.execute(
                "SELECT id, title, created_at, updated_at, focus_runs, gpx_attachments "
                "FROM conversations WHERE id = ?",
                (conv_id,),
            ).fetchone()
            if conv_row:
                conv = _row_to_conv(conn, conv_row)
    return jsonify({"plan": plan, "conv": conv})


@app.put("/coach_plan")
def coach_plan_put():
    """Upsert the captured coach plan. Body: { text, conv_id }."""
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    conv_id = body.get("conv_id") or None
    if not text:
        return jsonify({"error": "text required"}), 400
    payload = json.dumps({
        "text": text,
        "conv_id": conv_id,
        "captured_at": datetime.utcnow().isoformat() + "Z",
    })
    with _db() as conn:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES ('coach_plan', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (payload,),
        )
    return jsonify({"ok": True})


_MILE_M = 1609.344
_HALF_MARATHON_M = 21097.5
_MARATHON_M = 42195.0


def _unit_to_meters(value: float, unit: str | None) -> float | None:
    if value is None:
        return None
    u = (unit or "").strip().lower()
    if u in ("mile", "miles", "mi"):
        return value * _MILE_M
    if u in ("kilometer", "kilometers", "km", "kilometre", "kilometres"):
        return value * 1000.0
    if u in ("meter", "meters", "m", "metre", "metres"):
        return float(value)
    return None


def _parse_race_distance_from_title(title: str) -> float | None:
    """Best-effort race-distance parser. Returns meters or None.

    Prefers explicit number+unit patterns over the words "marathon"/"half",
    since race names like "Marathon Training Series 12M" embed those words
    even though the actual distance is the trailing number.
    """
    if not title:
        return None
    t = title.lower()

    # "N km" / "NK"
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*k(?:m)?\b", t)
    if m:
        return float(m.group(1)) * 1000.0

    # "N mile(s)" / "N mi"
    m = re.search(r"\b(\d+(?:\.\d+)?)\s*(?:mile|miles|mi)\b", t)
    if m:
        return float(m.group(1)) * _MILE_M

    # NYRR-style "12M" (uppercase M as miles suffix). Original case matters.
    m = re.search(r"(?<![A-Za-z])(\d+(?:\.\d+)?)\s*M(?![A-Za-z])", title)
    if m:
        return float(m.group(1)) * _MILE_M

    # Word-based fallbacks. Order: half before marathon, ultra → unknown.
    if re.search(r"\bultra[\s-]*marathon\b", t):
        return None
    if re.search(r"\bhalf[\s-]*marathon\b", t) or "13.1" in t:
        return _HALF_MARATHON_M
    if re.search(r"\bmarathon\b", t) or "26.2" in t:
        return _MARATHON_M
    if re.search(r"\bhalf\b", t):
        return _HALF_MARATHON_M

    return None


def _snap_to_standard(meters: float | None) -> float | None:
    """Snap near-standard race distances to canonical values so the frontend
    picker matches them as 5K/10K/Half/Marathon instead of a custom distance.
    """
    if meters is None:
        return None
    for std in (5000.0, 10000.0, _HALF_MARATHON_M, _MARATHON_M):
        # Within 1.5% of a standard race distance.
        if abs(meters - std) / std <= 0.015:
            return std
    return meters


def _infer_race_distance_m(item: dict) -> float | None:
    """Pull a race's distance from a Garmin calendar item, in meters.

    Order: explicit `distance` → `completionTarget` (with unit) → title parsing.
    """
    raw = item.get("distance")
    if raw is not None:
        try:
            return float(raw)
        except (TypeError, ValueError):
            pass

    target = item.get("completionTarget") or {}
    if (target.get("unitType") or "").lower() == "distance":
        m = _unit_to_meters(target.get("value"), target.get("unit"))
        if m is not None:
            return _snap_to_standard(m)

    return _snap_to_standard(_parse_race_distance_from_title(item.get("title") or ""))


@app.get("/upcoming_races")
def upcoming_races():
    """Scheduled races on the user's Garmin Connect calendar, from today forward."""
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503

    try:
        months_ahead = max(1, min(int(request.args.get("months", 6)), 24))
    except ValueError:
        months_ahead = 6

    debug = request.args.get("debug", "").lower() in ("1", "true", "yes")
    today = datetime.now().date()
    races: list[dict] = []
    raw_items: list[dict] = []
    cursor = today.replace(day=1)

    for _ in range(months_ahead):
        path = f"/calendar-service/year/{cursor.year}/month/{cursor.month - 1}"
        try:
            payload = garmin.connectapi(path) or {}
        except GarminConnectTooManyRequestsError:
            return jsonify({"error": "garmin rate-limited; try again later"}), 429
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

        items = payload.get("calendarItems") or []
        if debug:
            raw_items.extend(items)

        for item in items:
            item_type = (item.get("itemType") or "").lower()
            if item_type not in ("race", "event"):
                continue
            try:
                d = datetime.fromisoformat(item.get("date", "")).date()
            except ValueError:
                continue
            if d < today:
                continue
            races.append({
                "date": item["date"],
                "title": item.get("title") or "Race",
                "distance_m": _infer_race_distance_m(item),
                "url": item.get("url"),
                "id": item.get("id"),
                "item_type": item_type,
            })

        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)

    races.sort(key=lambda r: r["date"])
    if debug:
        return jsonify({"races": races, "raw_items": raw_items})
    return jsonify({"races": races})


@app.get("/activity/<activity_id>")
def activity_detail(activity_id: str):
    if garmin is None:
        return jsonify({"error": "not authenticated"}), 503
    try:
        details = garmin.get_activity_details(activity_id)
        try:
            splits = garmin.get_activity_splits(activity_id)
        except Exception:
            splits = None
        return jsonify({"details": details, "splits": splits})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def main():
    global garmin
    _init_db()
    try:
        garmin = login()
    except GarminConnectAuthenticationError as exc:
        print(f"Authentication failed: {exc}")
        sys.exit(1)

    port = int(os.environ.get("PACELAB_PORT", "8080"))
    print(f"\nPACELAB backend ready at http://localhost:{port}")
    print(f"Athlete: {garmin.username}")
    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    main()
