from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import List, Optional

import aiosqlite

from app.models.schemas import WearableSnapshot, WearableSnapshotRecord


class WearableRepository:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def insert_snapshot(self, snapshot: WearableSnapshot) -> None:
        await self._db.execute(
            """
            INSERT INTO wearable_snapshots
                (parent_id, date, steps, sleep_hours, resting_heart_rate,
                 active_minutes, mood_score, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.parent_id,
                snapshot.date.isoformat(),
                snapshot.steps,
                snapshot.sleep_hours,
                snapshot.resting_heart_rate,
                snapshot.active_minutes,
                snapshot.mood_score,
                datetime.utcnow().isoformat(),
            ),
        )
        await self._db.commit()

    async def upsert_snapshot(self, snapshot: WearableSnapshot) -> None:
        """Insert or update a snapshot for a given (parent_id, date) pair."""
        await self._db.execute(
            """
            INSERT INTO wearable_snapshots
                (parent_id, date, steps, sleep_hours, resting_heart_rate,
                 active_minutes, mood_score, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (
                snapshot.parent_id,
                snapshot.date.isoformat(),
                snapshot.steps,
                snapshot.sleep_hours,
                snapshot.resting_heart_rate,
                snapshot.active_minutes,
                snapshot.mood_score,
                datetime.utcnow().isoformat(),
            ),
        )
        # Update the row if it already existed with fresh Fitbit data
        await self._db.execute(
            """
            UPDATE wearable_snapshots
            SET steps = ?, sleep_hours = ?, resting_heart_rate = ?,
                active_minutes = ?
            WHERE parent_id = ? AND date = ?
            """,
            (
                snapshot.steps,
                snapshot.sleep_hours,
                snapshot.resting_heart_rate,
                snapshot.active_minutes,
                snapshot.parent_id,
                snapshot.date.isoformat(),
            ),
        )
        await self._db.commit()

    async def get_snapshots_by_parent(
        self, parent_id: str, days: int = 30
    ) -> List[WearableSnapshotRecord]:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        async with self._db.execute(
            """
            SELECT id, parent_id, date, steps, sleep_hours, resting_heart_rate,
                   active_minutes, mood_score, created_at
            FROM   wearable_snapshots
            WHERE  parent_id = ? AND date >= ?
            ORDER  BY date DESC
            """,
            (parent_id, cutoff),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            WearableSnapshotRecord(
                id=row["id"],
                parent_id=row["parent_id"],
                date=date.fromisoformat(row["date"]),
                steps=row["steps"],
                sleep_hours=row["sleep_hours"],
                resting_heart_rate=row["resting_heart_rate"],
                active_minutes=row["active_minutes"],
                mood_score=row["mood_score"],
                created_at=datetime.fromisoformat(row["created_at"]),
            )
            for row in rows
        ]


class FitbitTokenRepository:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def upsert(
        self,
        user_id: str,
        member_id: str,
        access_token: str,
        refresh_token: str,
        expires_at: datetime,
        fitbit_user_id: Optional[str] = None,
    ) -> None:
        await self._db.execute(
            """
            INSERT INTO fitbit_tokens
                (user_id, member_id, access_token, refresh_token, expires_at, fitbit_user_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, member_id) DO UPDATE SET
                access_token   = excluded.access_token,
                refresh_token  = excluded.refresh_token,
                expires_at     = excluded.expires_at,
                fitbit_user_id = excluded.fitbit_user_id,
                updated_at     = excluded.updated_at
            """,
            (
                user_id,
                member_id,
                access_token,
                refresh_token,
                expires_at.isoformat(),
                fitbit_user_id,
                datetime.utcnow().isoformat(),
            ),
        )
        await self._db.commit()

    async def get(self, user_id: str, member_id: str) -> Optional[dict]:
        async with self._db.execute(
            """
            SELECT user_id, member_id, access_token, refresh_token, expires_at, fitbit_user_id
            FROM   fitbit_tokens
            WHERE  user_id = ? AND member_id = ?
            """,
            (user_id, member_id),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "user_id": row["user_id"],
            "member_id": row["member_id"],
            "access_token": row["access_token"],
            "refresh_token": row["refresh_token"],
            "expires_at": datetime.fromisoformat(row["expires_at"]),
            "fitbit_user_id": row["fitbit_user_id"],
        }

    async def delete(self, user_id: str, member_id: str) -> None:
        await self._db.execute(
            "DELETE FROM fitbit_tokens WHERE user_id = ? AND member_id = ?",
            (user_id, member_id),
        )
        await self._db.commit()
