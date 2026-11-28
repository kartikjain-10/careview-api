"""Fitbit OAuth 2.0 integration.

Flow:
  1. GET /fitbit/authorize?member_id=X  → redirects browser to Fitbit consent page
  2. Fitbit redirects → GET /fitbit/callback?code=&state=  → exchanges code, stores tokens,
     redirects browser back to console /integrations?fitbit=connected
  3. POST /fitbit/sync?member_id=X      → fetches last 7 days from Fitbit, upserts wearable_snapshots
  4. GET  /fitbit/status?member_id=X    → returns {"connected": bool}
  5. DELETE /fitbit/disconnect?member_id=X → removes stored tokens
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.core.config import Settings
from app.core.dependencies import get_settings
from app.core.dependencies import get_current_user
from app.db.database import get_db
from app.db.repository import FitbitTokenRepository, WearableRepository
from app.models.schemas import WearableSnapshot

router = APIRouter(prefix="/fitbit", tags=["fitbit"])

FITBIT_AUTH_URL = "https://www.fitbit.com/oauth2/authorize"
FITBIT_TOKEN_URL = "https://api.fitbit.com/oauth2/token"
FITBIT_SCOPE = "activity heartrate sleep"


def _encode_state(user_id: str, member_id: str) -> str:
    payload = json.dumps({"u": user_id, "m": member_id})
    return base64.urlsafe_b64encode(payload.encode()).decode()


def _decode_state(state: str) -> tuple[str, str]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(state.encode()).decode())
        return payload["u"], payload["m"]
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")


@router.get("/authorize")
async def authorize(
    member_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    if not settings.fitbit_client_id:
        raise HTTPException(status_code=503, detail="Fitbit integration not configured")

    state = _encode_state(current_user["id"], member_id)
    params = {
        "client_id": settings.fitbit_client_id,
        "response_type": "code",
        "scope": FITBIT_SCOPE,
        "redirect_uri": settings.fitbit_redirect_uri,
        "state": state,
    }
    return RedirectResponse(url=f"{FITBIT_AUTH_URL}?{urlencode(params)}")


@router.get("/callback")
async def callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    settings: Settings = Depends(get_settings),
):
    console_url = settings.app_base_url

    if error or not code or not state:
        return RedirectResponse(url=f"{console_url}/integrations?fitbit=error&reason={error or 'missing_code'}")

    try:
        user_id, member_id = _decode_state(state)
    except HTTPException:
        return RedirectResponse(url=f"{console_url}/integrations?fitbit=error&reason=invalid_state")

    credentials = base64.b64encode(
        f"{settings.fitbit_client_id}:{settings.fitbit_client_secret}".encode()
    ).decode()

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            FITBIT_TOKEN_URL,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": settings.fitbit_redirect_uri,
            },
        )

    if resp.status_code != 200:
        return RedirectResponse(url=f"{console_url}/integrations?fitbit=error&reason=token_exchange_failed")

    token_data = resp.json()
    expires_at = datetime.utcnow() + timedelta(seconds=token_data.get("expires_in", 28800))

    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        await repo.upsert(
            user_id=user_id,
            member_id=member_id,
            access_token=token_data["access_token"],
            refresh_token=token_data["refresh_token"],
            expires_at=expires_at,
            fitbit_user_id=token_data.get("user_id"),
        )

    # Auto-sync the last 7 days right after connecting
    try:
        await _do_sync(user_id, member_id, settings, days=7)
    except Exception:
        pass  # sync failure shouldn't block the redirect

    return RedirectResponse(url=f"{console_url}/integrations?fitbit=connected")


@router.get("/status")
async def status(
    member_id: str,
    settings: Settings = Depends(get_settings),
    current_user: dict = Depends(get_current_user),
):
    async with get_db(settings) as db:
        repo = FitbitTokenRepository(db)
        token = await repo.get(current_user["id"], member_id)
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
        await repo.delete(current_user["id"], member_id)
    return {"disconnected": True}


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _refresh_token_if_needed(token: dict, settings: Settings) -> dict:
    if datetime.utcnow() < token["expires_at"] - timedelta(minutes=5):
        return token

    credentials = base64.b64encode(
        f"{settings.fitbit_client_id}:{settings.fitbit_client_secret}".encode()
    ).decode()

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            FITBIT_TOKEN_URL,
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
            },
        )

    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Fitbit token refresh failed — please reconnect")

    data = resp.json()
    new_expires = datetime.utcnow() + timedelta(seconds=data.get("expires_in", 28800))
    return {**token, "access_token": data["access_token"], "expires_at": new_expires}


async def _do_sync(user_id: str, member_id: str, settings: Settings, days: int = 7) -> int:
    async with get_db(settings) as db:
        fitbit_repo = FitbitTokenRepository(db)
        token = await fitbit_repo.get(user_id, member_id)

    if not token:
        raise HTTPException(status_code=404, detail="Fitbit not connected for this member")

    token = await _refresh_token_if_needed(token, settings)

    # Save refreshed token if it changed
    async with get_db(settings) as db:
        fitbit_repo = FitbitTokenRepository(db)
        await fitbit_repo.upsert(
            user_id=user_id,
            member_id=member_id,
            access_token=token["access_token"],
            refresh_token=token["refresh_token"],
            expires_at=token["expires_at"],
            fitbit_user_id=token.get("fitbit_user_id"),
        )

    headers = {"Authorization": f"Bearer {token['access_token']}"}
    snapshots: list[WearableSnapshot] = []

    async with httpx.AsyncClient() as client:
        for offset in range(days):
            day = (datetime.utcnow() - timedelta(days=offset)).date()
            date_str = day.isoformat()

            steps, active_minutes, resting_hr, sleep_hours = 0, 0, 0, 0.0

            # Activity summary
            act_resp = await client.get(
                f"https://api.fitbit.com/1/user/-/activities/date/{date_str}.json",
                headers=headers,
            )
            if act_resp.status_code == 200:
                act = act_resp.json().get("summary", {})
                steps = act.get("steps", 0)
                active_minutes = act.get("fairlyActiveMinutes", 0) + act.get("veryActiveMinutes", 0)

            # Resting heart rate
            hr_resp = await client.get(
                f"https://api.fitbit.com/1/user/-/activities/heart/date/{date_str}/1d.json",
                headers=headers,
            )
            if hr_resp.status_code == 200:
                hr_data = hr_resp.json().get("activities-heart", [])
                if hr_data:
                    resting_hr = hr_data[0].get("value", {}).get("restingHeartRate", 0) or 0

            # Sleep
            sleep_resp = await client.get(
                f"https://api.fitbit.com/1.2/user/-/sleep/date/{date_str}.json",
                headers=headers,
            )
            if sleep_resp.status_code == 200:
                sleep_data = sleep_resp.json().get("summary", {})
                total_minutes = sleep_data.get("totalMinutesAsleep", 0)
                sleep_hours = round(total_minutes / 60, 1)

            snapshots.append(
                WearableSnapshot(
                    parent_id=member_id,
                    date=day,
                    steps=steps,
                    sleep_hours=sleep_hours,
                    resting_heart_rate=resting_hr,
                    active_minutes=active_minutes,
                    mood_score=5,  # Fitbit doesn't track mood; keep neutral default
                )
            )

    async with get_db(settings) as db:
        wearable_repo = WearableRepository(db)
        for snapshot in snapshots:
            await wearable_repo.upsert_snapshot(snapshot)

    return len(snapshots)
