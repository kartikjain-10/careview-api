"""Google Health OAuth 2.0 integration (successor to Fitbit Web API).

Flow:
  1. GET /google-health/authorize-url?member_id=X (authenticated) → {"url"}; browser navigates there
  2. Google redirects → GET /google-health/callback?code=&state=  → exchange tokens,
     store, auto-sync, redirect to console /integrations?google_health=connected
  3. POST /google-health/sync?member_id=X      → fetch data, upsert wearable_snapshots
  4. GET  /google-health/status?member_id=X    → {"connected": bool}
  5. DELETE /google-health/disconnect?member_id=X → remove tokens
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.core.config import Settings
from app.core.dependencies import get_settings, get_current_user
from app.db.database import get_db
from app.db.repository import FitbitTokenRepository, WearableRepository
from app.models.schemas import WearableSnapshot

router = APIRouter(prefix="/google-health", tags=["google-health"])

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
# Google Health API v4 — where Google-account Fitbit devices sync. Google Fit has no Fitbit data.
GH_BASE = "https://health.googleapis.com/v4/users/me"

GOOGLE_HEALTH_SCOPES = " ".join([
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
    "https://www.googleapis.com/auth/googlehealth.profile.readonly",
])

# metric key → (Health API data type, extractor over a DailyRollupDataPoint)
ROLLUP_METRICS = {
    "steps": ("steps", lambda p: int(p.get("steps", {}).get("countSum", 0))),
    "active_minutes": ("active-zone-minutes", lambda p: sum(
        int(p.get("activeZoneMinutes", {}).get(k, 0))
        for k in ("sumInFatBurnHeartZone", "sumInCardioHeartZone", "sumInPeakHeartZone")
    )),
    "heart_rate": ("heart-rate", lambda p: round(p["heartRate"]["beatsPerMinuteAvg"]) if p.get("heartRate") else None),
    "calories": ("total-calories", lambda p: round(p["totalCalories"]["kcalSum"]) if p.get("totalCalories") else None),
    "distance": ("distance", lambda p: round(int(p.get("distance", {}).get("millimetersSum", 0)) / 1_000_000, 2)),
}


def _civil(d) -> dict:
    return {"date": {"year": d.year, "month": d.month, "day": d.day}}


def _civil_to_iso(c: dict) -> str:
    d = c.get("date", {})
    return f"{d.get('year'):04d}-{d.get('month'):02d}-{d.get('day'):02d}"


async def _fetch_rollup(client: httpx.AsyncClient, headers: dict, data_type: str, extract, start, end) -> dict:
    """Daily values for [start, end) keyed by ISO date."""
    endpoint = f"POST /v4/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp"
    try:
        r = await client.post(
            f"{GH_BASE}/dataTypes/{data_type}/dataPoints:dailyRollUp",
            headers=headers,
            json={"range": {"start": _civil(start), "end": _civil(end)}, "windowSizeDays": 1},
        )
    except Exception as exc:
        return {"endpoint": endpoint, "status": None, "ok": False, "daily": {}, "error": str(exc)}
    if r.status_code != 200:
        return {"endpoint": endpoint, "status": r.status_code, "ok": False, "daily": {}, "error": r.text[:300]}
    daily = {}
    for p in r.json().get("rollupDataPoints", []):
        val = extract(p)
        if val is not None:
            daily[_civil_to_iso(p.get("civilStartTime", {}))] = val
    return {"endpoint": endpoint, "status": 200, "ok": True, "daily": daily, "error": None}


async def _fetch_sleep(client: httpx.AsyncClient, headers: dict, start, end) -> dict:
    """Hours asleep per wake-up date, from sleep sessions."""
    endpoint = "GET /v4/users/me/dataTypes/sleep/dataPoints"
    try:
        r = await client.get(
            f"{GH_BASE}/dataTypes/sleep/dataPoints",
            headers=headers,
            params={
                "filter": f'sleep.interval.civil_end_time >= "{start}" '
                          f'AND sleep.interval.civil_end_time < "{end}"',
                "pageSize": 100,
            },
        )
    except Exception as exc:
        return {"endpoint": endpoint, "status": None, "ok": False, "daily": {}, "error": str(exc)}
    if r.status_code != 200:
        return {"endpoint": endpoint, "status": r.status_code, "ok": False, "daily": {}, "error": r.text[:300]}
    daily: dict = {}
    for dp in r.json().get("dataPoints", []):
        s = dp.get("sleep", {})
        minutes = int(s.get("summary", {}).get("minutesAsleep", 0))
        interval = s.get("interval", {})
        if not interval.get("endTime"):
            continue
        # civilEndTime is documented but not returned; derive local wake date from endTime + offset.
        end_utc = datetime.fromisoformat(interval["endTime"].replace("Z", "+00:00"))
        offset = int(str(interval.get("endUtcOffset", "0s")).rstrip("s") or 0)
        day = (end_utc + timedelta(seconds=offset)).date().isoformat()
        if minutes and str(start) <= day < str(end):
            daily[day] = round(daily.get(day, 0) + minutes / 60, 1)
    return {"endpoint": endpoint, "status": 200, "ok": True, "daily": daily, "error": None}


async def _fetch_all(headers: dict, days: int) -> dict:
    """All metrics for the last `days` local days (today inclusive)."""
    end = datetime.now().date() + timedelta(days=1)
    start = end - timedelta(days=days)
    async with httpx.AsyncClient(timeout=20) as client:
        out = {
            key: await _fetch_rollup(client, headers, dtype, extract, start, end)
            for key, (dtype, extract) in ROLLUP_METRICS.items()
        }
        out["sleep"] = await _fetch_sleep(client, headers, start, end)
    return out


_STATE_TTL_S = 900


def _state_sig(payload: str, settings: Settings) -> str:
    return hmac.new(settings.google_health_client_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _encode_state(user_id: str, member_id: str, settings: Settings) -> str:
    """Signed so the public callback can't be fed a forged user id."""
    payload = base64.urlsafe_b64encode(
        json.dumps({"u": user_id, "m": member_id, "t": int(datetime.utcnow().timestamp())}).encode()
    ).decode()
    return f"{payload}.{_state_sig(payload, settings)}"


def _decode_state(state: str, settings: Settings) -> tuple:
    try:
        payload, sig = state.rsplit(".", 1)
        if not hmac.compare_digest(sig, _state_sig(payload, settings)):
            raise ValueError("bad signature")
        data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode())
        if datetime.utcnow().timestamp() - data["t"] > _STATE_TTL_S:
            raise ValueError("expired")
        return data["u"], data["m"]
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")


@router.get("/authorize-url")
async def authorize_url(
    member_id: str = "self",
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    """Returns the Google consent URL. Fetched with normal auth headers, then the browser navigates to it."""
    if not settings.google_health_client_id:
        raise HTTPException(status_code=503, detail="Google Health integration not configured")
    state = _encode_state(str(current_user["id"]), member_id, settings)
    params = {
        "client_id": settings.google_health_client_id,
        "redirect_uri": settings.google_health_redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_HEALTH_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return {"url": f"{GOOGLE_AUTH_URL}?{urlencode(params)}"}


@router.get("/callback")
async def callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    settings: Settings = Depends(get_settings),
):
    console_url = settings.app_base_url

    if error or not code or not state:
        return RedirectResponse(
            url=f"{console_url}/fitbit-dashboard?google_health=error&reason={error or 'missing_code'}"
        )

    try:
        user_id, member_id = _decode_state(state, settings)
    except HTTPException:
        return RedirectResponse(
            url=f"{console_url}/fitbit-dashboard?google_health=error&reason=invalid_state"
        )

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_health_client_id,
                "client_secret": settings.google_health_client_secret,
                "redirect_uri": settings.google_health_redirect_uri,
                "grant_type": "authorization_code",
            },
        )

    if resp.status_code != 200:
        return RedirectResponse(
            url=f"{console_url}/fitbit-dashboard?google_health=error&reason=token_exchange_failed"
        )

    token_data = resp.json()
    expires_at = datetime.utcnow() + timedelta(seconds=token_data.get("expires_in", 3600))

    # Reuse FitbitTokenRepository with member_id prefix to distinguish Google tokens
    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        await repo.upsert(
            user_id=user_id,
            member_id=f"gh:{member_id}",
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token", ""),
            expires_at=expires_at,
            fitbit_user_id=None,
        )

    try:
        await _do_sync(user_id, member_id, settings, days=7)
    except Exception:
        pass

    return RedirectResponse(url=f"{console_url}/fitbit-dashboard?google_health=connected")


@router.get("/status")
async def status(
    member_id: str,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        token = await repo.get(current_user["id"], f"gh:{member_id}")
    return {"connected": token is not None}


@router.post("/sync")
async def sync(
    member_id: str,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    rows = await _do_sync(current_user["id"], member_id, settings, days=7)
    return {"synced_days": rows}


@router.delete("/disconnect")
async def disconnect(
    member_id: str,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        await repo.delete(current_user["id"], f"gh:{member_id}")
    return {"disconnected": True}


@router.get("/diagnostic")
async def diagnostic(
    member_id: str = "self",
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    """Full diagnostic of the Google Health integration. Never exposes credentials."""
    now = datetime.utcnow()
    result: dict = {
        "configured": bool(settings.google_health_client_id),
        "redirect_uri": settings.google_health_redirect_uri,
        "scopes": GOOGLE_HEALTH_SCOPES.split(),
        "connected": False,
        "token_valid": False,
        "token_expires_in_seconds": None,
        "token_expires_at": None,
        "health_user_id": None,
        "legacy_user_id": None,
        "tests": {},
        "last_checked": now.isoformat() + "Z",
    }

    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        token = await repo.get(current_user["id"], f"gh:{member_id}")

    if not token:
        return result

    result["connected"] = True

    expires_at = token["expires_at"]
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at)
        except Exception:
            expires_at = now

    remaining = (expires_at - now).total_seconds()
    result["token_expires_in_seconds"] = max(0, int(remaining))
    result["token_expires_at"] = expires_at.isoformat() + "Z"
    result["token_valid"] = remaining > 60

    if not result["token_valid"]:
        return result

    headers = {"Authorization": f"Bearer {token['access_token']}"}

    async with httpx.AsyncClient(timeout=10) as client:
        try:
            r = await client.get(f"{GH_BASE}/identity", headers=headers)
            ok = r.status_code == 200
            result["tests"]["identity"] = {
                "endpoint": "GET /v4/users/me/identity",
                "status": r.status_code, "ok": ok,
                "error": None if ok else r.text[:300],
            }
            if ok:
                data = r.json()
                result["health_user_id"] = data.get("healthUserId")
                result["legacy_user_id"] = data.get("legacyUserId")
        except Exception as exc:
            result["tests"]["identity"] = {"endpoint": "GET /v4/users/me/identity", "status": None, "ok": False, "error": str(exc)}

    # 7 days so the AI assistant can reason about weekly trends; cards show the latest day.
    for key, res in (await _fetch_all(headers, days=7)).items():
        daily = res.pop("daily")
        latest = max(daily) if daily else None
        result["tests"][key] = {
            **res,
            "value": daily.get(latest) if latest else None,
            "date": latest or datetime.now().date().isoformat(),
            "history": dict(sorted(daily.items())),
        }

    result["summary"] = {
        "total": len(result["tests"]),
        "passing": sum(1 for t in result["tests"].values() if t.get("ok")),
        "failing": sum(1 for t in result["tests"].values() if not t.get("ok")),
    }

    return result


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _refresh_token_if_needed(token: dict, settings: Settings) -> dict:
    if datetime.utcnow() < token["expires_at"] - timedelta(minutes=5):
        return token

    if not token.get("refresh_token"):
        raise HTTPException(status_code=401, detail="Google token expired — please reconnect")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": settings.google_health_client_id,
                "client_secret": settings.google_health_client_secret,
            },
        )

    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google token refresh failed — please reconnect")

    data = resp.json()
    new_expires = datetime.utcnow() + timedelta(seconds=data.get("expires_in", 3600))
    return {**token, "access_token": data["access_token"], "expires_at": new_expires}


async def _valid_token(user_id: str, member_id: str, settings: Settings) -> dict:
    async with get_db(settings) as db:
        token = await FitbitTokenRepository(db).get(user_id, f"gh:{member_id}")
    if not token:
        raise HTTPException(status_code=404, detail="Google Health not connected for this member")
    refreshed = await _refresh_token_if_needed(token, settings)
    if refreshed["access_token"] != token["access_token"]:
        async with get_db(settings) as db:
            await FitbitTokenRepository(db).upsert(
                user_id=user_id,
                member_id=f"gh:{member_id}",
                access_token=refreshed["access_token"],
                refresh_token=refreshed.get("refresh_token", ""),
                expires_at=refreshed["expires_at"],
                fitbit_user_id=None,
            )
    return refreshed


async def _do_sync(user_id: str, member_id: str, settings: Settings, days: int = 7) -> int:
    token = await _valid_token(user_id, member_id, settings)
    headers = {"Authorization": f"Bearer {token['access_token']}"}
    data = await _fetch_all(headers, days=days)
    if not any(res["ok"] for res in data.values()):
        first = next(iter(data.values()))
        raise HTTPException(status_code=502, detail=f"Google Health API error {first['status']}: {first['error']}")

    snapshots: list[WearableSnapshot] = []
    today = datetime.now().date()
    for offset in range(days):
        day = today - timedelta(days=offset)
        key = day.isoformat()
        snapshots.append(
            WearableSnapshot(
                parent_id=member_id,
                date=day,
                steps=data["steps"]["daily"].get(key, 0),
                sleep_hours=data["sleep"]["daily"].get(key, 0.0),
                resting_heart_rate=data["heart_rate"]["daily"].get(key, 0),
                active_minutes=data["active_minutes"]["daily"].get(key, 0),
                mood_score=5,
            )
        )

    async with get_db(settings) as db:
        wearable_repo = WearableRepository(db)
        for snapshot in snapshots:
            await wearable_repo.upsert_snapshot(snapshot)

    return len(snapshots)


# ─────────────────────────────────────────────────────────────────────────────
# Range metrics + analytical insights
# ─────────────────────────────────────────────────────────────────────────────

_ROLLUP_14_DAY = {"heart-rate", "total-calories", "active-minutes", "calories-in-heart-rate-zone"}
STEP_GOAL = 10_000
SLEEP_GOAL_H = 7.0
AZM_WEEKLY_GOAL = 150  # WHO guideline
BASELINE_DAYS = 14
_METRICS_CACHE: dict = {}  # (user, member, days) → (expires_ts, payload)
_METRICS_TTL_S = 120


async def _rollup_range(client, headers, sem, data_type, extract, start, end) -> tuple:
    """Google caps rollup ranges (14 or 90 days), so split into windows and merge."""
    step = 14 if data_type in _ROLLUP_14_DAY else 90
    windows, cur = [], start
    while cur < end:
        windows.append((cur, min(cur + timedelta(days=step), end)))
        cur += timedelta(days=step)

    async def one(a, b):
        async with sem:
            return await _fetch_rollup(client, headers, data_type, extract, a, b)

    results = await asyncio.gather(*(one(a, b) for a, b in windows))
    daily = {}
    for res in results:
        daily.update(res["daily"])
    err = next((res for res in results if not res["ok"]), None)
    return daily, (None if err is None else {"status": err["status"], "error": err["error"]})


async def _list_all(client, headers, sem, data_type, filter_expr, page_size) -> tuple:
    points, token = [], None
    while True:
        params = {"filter": filter_expr, "pageSize": page_size}
        if token:
            params["pageToken"] = token
        async with sem:
            r = await client.get(f"{GH_BASE}/dataTypes/{data_type}/dataPoints", headers=headers, params=params)
        if r.status_code != 200:
            return points, {"status": r.status_code, "error": r.text[:300]}
        body = r.json()
        points.extend(body.get("dataPoints", []))
        token = body.get("nextPageToken")
        if not token:
            return points, None


def _local(ts: str, offset: Optional[str]) -> datetime:
    utc = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return (utc + timedelta(seconds=int(str(offset or "0s").rstrip("s") or 0))).replace(tzinfo=None)


async def _sleep_range(client, headers, sem, start, end) -> tuple:
    points, err = await _list_all(
        client, headers, sem, "sleep",
        f'sleep.interval.civil_end_time >= "{start}" AND sleep.interval.civil_end_time < "{end}"', 25,
    )
    nights: dict = {}
    for dp in points:
        s = dp.get("sleep", {})
        iv = s.get("interval", {})
        if not iv.get("endTime"):
            continue
        bed, wake = _local(iv["startTime"], iv.get("startUtcOffset")), _local(iv["endTime"], iv.get("endUtcOffset"))
        day = wake.date().isoformat()
        if not (str(start) <= day < str(end)):
            continue
        summ = s.get("summary", {})
        stages = {st.get("type", "").lower(): int(st.get("minutes", 0)) for st in summ.get("stagesSummary", [])}
        n = nights.setdefault(day, {"asleep_min": 0, "awake_min": 0, "deep_min": 0, "rem_min": 0, "light_min": 0, "bedtime": None, "waketime": None, "_main_len": -1})
        n["asleep_min"] += int(summ.get("minutesAsleep", 0))
        n["awake_min"] += int(summ.get("minutesAwake", 0))
        for k in ("deep", "rem", "light"):
            n[f"{k}_min"] += stages.get(k, 0)
        length = (wake - bed).total_seconds()
        if s.get("metadata", {}).get("mainSleep") or length > n["_main_len"]:
            n["_main_len"] = length
            n["bedtime"], n["waketime"] = bed.isoformat(timespec="minutes"), wake.isoformat(timespec="minutes")
    for n in nights.values():
        n.pop("_main_len")
    return nights, err


async def _daily_summary_range(client, headers, sem, data_type, field, value_fn, start, end) -> tuple:
    """Daily summary types (resting HR, HRV) may have several sources; prefer the Fitbit device."""
    filt = f'{data_type.replace("-", "_")}.date >= "{start}" AND {data_type.replace("-", "_")}.date < "{end}"'
    points, err = await _list_all(client, headers, sem, data_type, filt, 1000)
    daily, sources = {}, set()
    for dp in points:
        body = dp.get(field, {})
        val = value_fn(body)
        if not val:
            continue
        day = _civil_to_iso({"date": body.get("date", {})})
        src = dp.get("dataSource", {})
        name = src.get("device", {}).get("displayName") or {"HEALTH_KIT": "Apple Health", "FITBIT": "Fitbit"}.get(src.get("platform"), src.get("platform"))
        if name:
            sources.add(name)
        if day not in daily or src.get("platform") == "FITBIT":
            daily[day] = val
    return daily, err, sources


def _stats(values: list) -> Optional[dict]:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return {"avg": round(sum(vals) / len(vals), 1), "min": min(vals), "max": max(vals), "total": round(sum(vals), 1), "days": len(vals)}


def _pct(cur, prev) -> Optional[float]:
    if cur is None or not prev:
        return None
    return round((cur - prev) / prev * 100, 1)


def _clamp(x, lo=0, hi=100) -> int:
    return int(max(lo, min(hi, round(x))))


def _minutes_of_day(iso: str, pivot_hour: int = 12) -> int:
    """Minutes after noon, so a 23:30 and a 00:30 bedtime are 60 min apart, not 23h."""
    t = datetime.fromisoformat(iso)
    return ((t.hour - pivot_hour) % 24) * 60 + t.minute


def _scores(day: dict, baseline: dict) -> dict:
    sleep = None
    if day.get("sleep_hours"):
        asleep = day.get("sleep_asleep_min") or 0
        restorative = ((day.get("sleep_deep_min") or 0) + (day.get("sleep_rem_min") or 0)) / asleep if asleep else 0
        eff = asleep / (asleep + (day.get("sleep_awake_min") or 0)) if asleep else 0
        sleep = _clamp(min(day["sleep_hours"] / 8, 1) * 60 + min(restorative / 0.4, 1) * 25 + eff * 15)
    recovery = None
    if day.get("resting_hr") and baseline.get("resting_hr"):
        score = 70 + (baseline["resting_hr"] - day["resting_hr"]) * 4
        if day.get("hrv") and baseline.get("hrv"):
            score += (day["hrv"] / baseline["hrv"] - 1) * 60
        recovery = _clamp(score)
    activity = None
    if day.get("steps") is not None:
        activity = _clamp(min(day["steps"] / STEP_GOAL, 1) * 60 + min((day.get("active_minutes") or 0) / (AZM_WEEKLY_GOAL / 7), 1) * 40)
    return {"sleep": sleep, "recovery": recovery, "activity": activity}


def _insights(cur: list, prev: list, summary: dict, days: int) -> list:
    out = []

    prev_label = "yesterday" if days == 1 else f"previous {days} days"

    def add(tone, metric, title, detail):
        out.append({"tone": tone, "metric": metric, "title": title, "detail": detail})

    steps = summary.get("steps")
    if days == 1:
        if steps:
            left = STEP_GOAL - int(steps["total"])
            add("positive" if left <= 0 else "neutral", "steps", f"{int(steps['total']):,} steps so far today",
                "Daily goal reached." if left <= 0 else f"{left:,} more to reach {STEP_GOAL:,}. The day is still in progress.")
        steps = None
    if steps:
        hit = sum(1 for d in cur if (d.get("steps") or 0) >= STEP_GOAL)
        tone = "positive" if steps["avg"] >= STEP_GOAL else "neutral" if steps["avg"] >= 7000 else "warning"
        add(tone, "steps", f"{round(steps['avg']):,} steps a day on average",
            f"You hit {STEP_GOAL:,} steps on {hit} of {steps['days']} days.")
        if steps.get("change_pct") is not None and abs(steps["change_pct"]) >= 5:
            up = steps["change_pct"] > 0
            add("positive" if up else "warning", "steps",
                f"Steps {'up' if up else 'down'} {abs(steps['change_pct']):.0f}% vs {prev_label}",
                f"{round(steps['prev_avg']):,} → {round(steps['avg']):,} average daily steps.")
        best = max((d for d in cur if d.get("steps")), key=lambda d: d["steps"], default=None)
        if best and days > 1:
            add("neutral", "steps", "Most active day",
                f"{datetime.fromisoformat(best['date']).strftime('%A, %d %b')} with {best['steps']:,} steps.")

    sleep = summary.get("sleep_hours")
    if sleep:
        short = sum(1 for d in cur if d.get("sleep_hours") and d["sleep_hours"] < SLEEP_GOAL_H)
        tone = "positive" if sleep["avg"] >= SLEEP_GOAL_H and short <= sleep["days"] / 3 else \
            "neutral" if sleep["avg"] >= SLEEP_GOAL_H - 0.5 else "warning"
        add(tone, "sleep",
            f"{sleep['avg']:.1f} h {'last night' if days == 1 else 'average sleep'}",
            f"{short} of {sleep['days']} nights were under {SLEEP_GOAL_H:.0f} hours." if short else f"Every night reached {SLEEP_GOAL_H:.0f}+ hours.")
    bedtimes = [_minutes_of_day(d["bedtime"]) for d in cur if d.get("bedtime")]
    if len(bedtimes) >= 3:
        mean = sum(bedtimes) / len(bedtimes)
        sd = (sum((b - mean) ** 2 for b in bedtimes) / len(bedtimes)) ** 0.5
        avg_bed = (datetime(2000, 1, 1, 12) + timedelta(minutes=mean)).strftime("%-I:%M %p")
        add("positive" if sd <= 30 else "neutral" if sd <= 60 else "warning", "sleep",
            f"Bedtime varies by ±{int(sd)} min",
            f"Average bedtime {avg_bed}. A steadier schedule (within ±30 min) usually improves sleep quality.")

    rhr = summary.get("resting_hr")
    if rhr and rhr.get("change_pct") is not None and rhr.get("prev_avg"):
        diff = rhr["avg"] - rhr["prev_avg"]
        if abs(diff) >= 1:
            add("positive" if diff < 0 else "warning", "resting_hr",
                f"Resting heart rate {'down' if diff < 0 else 'up'} {abs(diff):.0f} bpm",
                f"{rhr['prev_avg']:.0f} → {rhr['avg']:.0f} bpm vs {prev_label}. "
                + ("Lower usually signals better recovery." if diff < 0 else "Can indicate stress, illness or under-recovery."))
    hrv = summary.get("hrv")
    if hrv and hrv.get("change_pct") is not None and abs(hrv["change_pct"]) >= 5:
        up = hrv["change_pct"] > 0
        add("positive" if up else "warning", "hrv", f"HRV {'up' if up else 'down'} {abs(hrv['change_pct']):.0f}%",
            f"{hrv['prev_avg']:.0f} → {hrv['avg']:.0f} ms. Higher HRV generally means your body is well recovered.")

    azm = summary.get("active_minutes")
    if azm and days > 1:
        goal = round(AZM_WEEKLY_GOAL * azm["days"] / 7)
        add("positive" if azm["total"] >= goal else "warning", "active_minutes",
            f"{round(azm['total'])} active zone minutes",
            f"WHO recommends ~{goal} for {azm['days']} days (150/week). "
            + ("You're above it." if azm["total"] >= goal else f"{int(goal - azm['total'])} min short."))

    pairs = [(cur[i - 1].get("sleep_hours"), cur[i].get("steps")) for i in range(1, len(cur))]
    good = [s for h, s in pairs if h and s is not None and h >= SLEEP_GOAL_H]
    poor = [s for h, s in pairs if h and s is not None and h < SLEEP_GOAL_H]
    if len(good) >= 2 and len(poor) >= 2:
        g, p = sum(good) / len(good), sum(poor) / len(poor)
        if abs(g - p) / max(p, 1) >= 0.1:
            add("neutral", "sleep", "Sleep and activity are linked",
                f"After {SLEEP_GOAL_H:.0f}+ h nights you averaged {int(g):,} steps the next day vs {int(p):,} after shorter nights.")

    if days >= 14 and steps:
        wk = [d["steps"] for d in cur if d.get("steps") is not None and datetime.fromisoformat(d["date"]).weekday() < 5]
        we = [d["steps"] for d in cur if d.get("steps") is not None and datetime.fromisoformat(d["date"]).weekday() >= 5]
        if wk and we:
            a, b = sum(wk) / len(wk), sum(we) / len(we)
            add("neutral", "steps", f"{'Weekends' if b > a else 'Weekdays'} are your active days",
                f"Weekdays {int(a):,} vs weekends {int(b):,} average steps.")
    return out


SERIES_FIELDS = {
    "steps": "steps", "active_minutes": "active_minutes", "heart_rate": "heart_rate",
    "calories": "calories", "distance": "distance",
}


async def _metrics_payload(headers: dict, days: int) -> dict:
    today = datetime.now().date()
    end = today + timedelta(days=1)
    start = end - timedelta(days=days)
    prev_start = start - timedelta(days=days)
    # Reach back far enough that the first day in range has a full 14-day scoring baseline.
    fetch_start = min(prev_start, start - timedelta(days=BASELINE_DAYS))
    sem = asyncio.Semaphore(8)

    async with httpx.AsyncClient(timeout=30) as client:
        rollups = await asyncio.gather(*(
            _rollup_range(client, headers, sem, dtype, extract, fetch_start, end)
            for dtype, extract in ROLLUP_METRICS.values()
        ))
        (sleep, sleep_err), (rhr, rhr_err, src1), (hrv, hrv_err, src2) = await asyncio.gather(
            _sleep_range(client, headers, sem, fetch_start, end),
            _daily_summary_range(client, headers, sem, "daily-resting-heart-rate", "dailyRestingHeartRate",
                                 lambda b: int(b.get("beatsPerMinute", 0)) or None, fetch_start, end),
            _daily_summary_range(client, headers, sem, "daily-heart-rate-variability", "dailyHeartRateVariability",
                                 lambda b: round(b["averageHeartRateVariabilityMilliseconds"], 1)
                                 if b.get("averageHeartRateVariabilityMilliseconds") else None, fetch_start, end),
        )

    errors = {key: err for key, (_, err) in zip(ROLLUP_METRICS, rollups) if err}
    errors.update({k: e for k, e in (("sleep", sleep_err), ("resting_hr", rhr_err), ("hrv", hrv_err)) if e})
    daily_by_metric = {key: daily for key, (daily, _) in zip(ROLLUP_METRICS, rollups)}

    def row(d) -> dict:
        iso = d.isoformat()
        night = sleep.get(iso) or {}
        r = {"date": iso}
        for key in ROLLUP_METRICS:
            r[key] = daily_by_metric[key].get(iso)
        r.update({
            "resting_hr": rhr.get(iso), "hrv": hrv.get(iso),
            "sleep_hours": round(night["asleep_min"] / 60, 2) if night.get("asleep_min") else None,
            "sleep_asleep_min": night.get("asleep_min"), "sleep_awake_min": night.get("awake_min"),
            "sleep_deep_min": night.get("deep_min"), "sleep_rem_min": night.get("rem_min"),
            "sleep_light_min": night.get("light_min"),
            "bedtime": night.get("bedtime"), "waketime": night.get("waketime"),
        })
        return r

    cur = [row(start + timedelta(days=i)) for i in range(days)]
    prev = [row(prev_start + timedelta(days=i)) for i in range(days)]

    # Today's activity is partial; leave it out of multi-day activity averages so it doesn't drag them down.
    activity_keys = {"steps", "active_minutes", "calories", "distance"}
    summary = {}
    for key in list(ROLLUP_METRICS) + ["resting_hr", "hrv", "sleep_hours", "sleep_deep_min"]:
        rows = [d for d in cur if not (days > 1 and key in activity_keys and d["date"] == today.isoformat())]
        s = _stats([d[key] for d in rows])
        p = _stats([d[key] for d in prev])
        if s:
            s["prev_avg"] = p["avg"] if p else None
            s["change_pct"] = _pct(s["avg"], p["avg"] if p else None)
            summary[key] = s

    # Each day is scored against the 14 days before it, so a day's score is the same in every range.
    rows_by_date = {d["date"]: d for d in prev + cur}

    def day_scores(r: dict) -> dict:
        d0 = datetime.fromisoformat(r["date"]).date()
        window = [rows_by_date.get(str(d0 - timedelta(days=i))) or row(d0 - timedelta(days=i))
                  for i in range(1, BASELINE_DAYS + 1)]
        base = {k: (_stats([w[k] for w in window]) or {}).get("avg") for k in ("resting_hr", "hrv")}
        return _scores(r, base)

    for r in cur:
        r["scores"] = day_scores(r)
    today_row = cur[-1]

    def avg_score(key: str) -> Optional[int]:
        # Today's activity is partial, so it's left out of multi-day activity averages.
        vals = [r["scores"][key] for r in cur
                if r["scores"][key] is not None and not (days > 1 and key == "activity" and r["date"] == today.isoformat())]
        return round(sum(vals) / len(vals)) if vals else None

    range_scores = today_row["scores"] if days == 1 else {k: avg_score(k) for k in ("sleep", "recovery", "activity")}

    return {
        "range": {"days": days, "start": str(start), "end": str(today)},
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": today_row,
        "scores": range_scores,
        "scores_today": today_row["scores"],
        "series": cur,
        "summary": summary,
        "insights": _insights(cur, prev, summary, days),
        "sources": sorted(src1 | src2),
        "goals": {"steps": STEP_GOAL, "sleep_hours": SLEEP_GOAL_H, "active_minutes_weekly": AZM_WEEKLY_GOAL},
        "errors": errors,
    }


@router.get("/metrics")
async def metrics(
    member_id: str = "self",
    days: int = Query(7, ge=1, le=90),
    refresh: bool = False,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    key = (current_user["id"], member_id, days)
    now = datetime.now().timestamp()
    cached = _METRICS_CACHE.get(key)
    if cached and cached[0] > now and not refresh:
        return cached[1]
    token = await _valid_token(current_user["id"], member_id, settings)
    payload = await _metrics_payload({"Authorization": f"Bearer {token['access_token']}"}, days)
    if not payload["errors"]:
        _METRICS_CACHE[key] = (now + _METRICS_TTL_S, payload)
    return payload


# ─────────────────────────────────────────────────────────────────────────────
# Groq AI health chat
# ─────────────────────────────────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    member_id: str = "self"
    context: Optional[dict] = None  # metrics/diagnostic data passed from the frontend
    model: str = "groq"


def _chat_providers(settings: Settings) -> dict:
    """All OpenAI-compatible chat endpoints. `merge_system`: Gemma has no system role."""
    return {
        "groq": {
            "label": "Groq · Qwen3", "url": "https://api.groq.com/openai/v1/chat/completions",
            "key": settings.groq_api_key, "model": "qwen/qwen3.8-27b", "timeout": 30, "merge_system": False,
        },
        "gemma": {
            "label": "Gemma 4 (free)", "url": "https://openrouter.ai/api/v1/chat/completions",
            "key": settings.openrouter_api_key, "model": settings.openrouter_model, "timeout": 60, "merge_system": True,
        },
        "sarvam": {
            "label": "Sarvam 105B", "url": "https://api.sarvam.ai/v1/chat/completions",
            "key": settings.sarvam_api_key, "model": settings.sarvam_model, "timeout": 60, "merge_system": False,
            "auth_header": "api-subscription-key",
        },
        "medgemma": {
            "label": "MedGemma 4B (local)", "url": f"{settings.ollama_base_url.rstrip('/')}/v1/chat/completions",
            "key": "ollama", "model": settings.ollama_medgemma_model, "timeout": 180, "merge_system": True,
        },
    }


async def _provider_status(pid: str, p: dict, settings: Settings) -> tuple:
    if pid == "medgemma":
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                r = await client.get(f"{settings.ollama_base_url.rstrip('/')}/api/tags")
            names = {m.get("name") for m in r.json().get("models", [])}
            if p["model"] in names or f"{p['model']}:latest" in names:
                return True, None
            return False, f"Run `ollama pull {p['model']}` on the server"
        except Exception:
            return False, "Only available when the backend runs next to Ollama"
    if not p["key"]:
        return False, "API key not configured on the server"
    return True, None


@router.get("/chat/models")
async def chat_models(settings: Settings = Depends(get_settings), current_user: dict = Depends(get_current_user)):
    out = []
    for pid, p in _chat_providers(settings).items():
        ok, reason = await _provider_status(pid, p, settings)
        out.append({"id": pid, "label": p["label"], "model": p["model"], "available": ok, "reason": reason})
    return {"models": out}


@router.post("/chat")
async def health_chat(
    body: ChatRequest,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    """Health assistant over the user's wearable data, using the chosen model."""
    providers = _chat_providers(settings)
    provider = providers.get(body.model)
    if not provider:
        raise HTTPException(status_code=400, detail=f"Unknown model '{body.model}'")
    ok, reason = await _provider_status(body.model, provider, settings)
    if not ok:
        raise HTTPException(status_code=503, detail=f"{provider['label']} unavailable: {reason}")

    # Build health context string from diagnostic data passed by frontend
    ctx = body.context or {}
    tests = ctx.get("tests", {}) if isinstance(ctx, dict) else {}
    data_lines = []
    if isinstance(ctx, dict) and ctx.get("series"):
        cols = ["steps", "active_minutes", "resting_hr", "hrv", "calories", "distance", "sleep_hours", "bedtime"]
        data_lines.append(f"Daily data for the selected {ctx.get('range', {}).get('days', '?')}-day range (date | " + " | ".join(cols) + "):")
        for d in ctx["series"]:
            data_lines.append(f"- {d.get('date')} | " + " | ".join(str(d.get(c, '-')) for c in cols))
        for ins in ctx.get("insights", []):
            data_lines.append(f"* Insight: {ins.get('title')} — {ins.get('detail')}")
    for key, test in tests.items():
        if not isinstance(test, dict) or key == "identity":
            continue
        history = test.get("history") or {}
        if history:
            series = ", ".join(f"{d}: {v}" for d, v in history.items())
            data_lines.append(f"- {key} (last 7 days): {series}")
        elif test.get("ok"):
            data_lines.append(f"- {key}: no data recorded in the last 7 days")
        else:
            data_lines.append(f"- {key}: unavailable")

    units = (
        "Units: steps=count, active_minutes=active zone minutes, heart_rate=avg bpm, calories=kcal, distance=km, sleep=hours asleep.\n"
        f"Today is {datetime.now().strftime('%Y-%m-%d %H:%M')} local time; today's activity totals are partial "
        "(the day is still in progress) — do not treat them as a decline. Sleep is keyed by wake-up date."
    )
    health_summary = ("\n".join(data_lines) + "\n" + units) if data_lines else "No health data available yet — the user may need to connect their Fitbit."

    system_prompt = f"""You are CareView's AI health assistant. You analyze Fitbit and Google Fitness data to give clear, actionable health insights.

Current user health data:
{health_summary}

Guidelines:
- Be concise and friendly, like a knowledgeable health coach
- Reference specific numbers from the data when available
- If data is missing, acknowledge it and give general wellness advice
- Never diagnose medical conditions
- Keep responses under 200 words unless the user asks for detail
- Use plain language, no jargon"""

    if provider["merge_system"]:
        messages = [{"role": "user", "content": f"{system_prompt}\n\nUser question: {body.message}"}]
    else:
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": body.message}]

    try:
        async with httpx.AsyncClient(timeout=provider["timeout"]) as client:
            resp = await client.post(
                provider["url"],
                headers={
                    **({provider["auth_header"]: provider["key"]} if provider.get("auth_header")
                       else {"Authorization": f"Bearer {provider['key']}"}),
                    "Content-Type": "application/json",
                },
                json={"model": provider["model"], "messages": messages, "max_tokens": 500, "temperature": 0.5},
            )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail=f"{provider['label']} took too long to respond")

    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"{provider['label']} error: {resp.text[:200]}")

    reply = resp.json()["choices"][0]["message"]["content"] or ""
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip()
    return {"reply": reply, "model": provider["model"], "provider": body.model}
