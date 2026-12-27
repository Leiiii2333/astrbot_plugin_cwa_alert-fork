"""Dedicated async SQLite store for CWA Alert seen-event deduplication."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from . import china_service as service


class SeenEventsStore:
    """Persist seen alert fingerprints in a dedicated SQLite DB with TTL pruning."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Open the SQLite database and ensure schema/indexes exist."""
        async with self._lock:
            if self._conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(str(self.db_path))
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_events (
                    fingerprint TEXT PRIMARY KEY,
                    category TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_seen_epoch REAL NOT NULL,
                    dispatchable INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            await conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_seen_events_epoch
                ON seen_events(last_seen_epoch)
                """
            )
            await conn.commit()
            self._conn = conn

    async def close(self) -> None:
        """Close the underlying SQLite connection."""
        async with self._lock:
            conn = self._conn
            self._conn = None
            if conn is not None:
                await conn.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SeenEventsStore is not initialized.")
        return self._conn

    @staticmethod
    def _parse_timestamp(value: Any, fallback: datetime) -> datetime:
        text = str(value or "").strip()
        if not text:
            return fallback
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=service.CHINA_TIMEZONE)
        return parsed

    async def get(self, fingerprint: str) -> dict[str, Any] | None:
        """Fetch a single seen-event record by fingerprint."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT fingerprint, category, first_seen_at, last_seen_at,
                       last_seen_epoch, dispatchable
                FROM seen_events
                WHERE fingerprint = ?
                """,
                (str(fingerprint),),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "fingerprint": row["fingerprint"],
            "category": row["category"],
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
            "last_seen_epoch": float(row["last_seen_epoch"]),
            "dispatchable": bool(row["dispatchable"]),
        }

    async def mark_seen(
        self,
        event: Any,
        *,
        dispatchable: bool,
        retention_days: int = service.STATE_RETENTION_DAYS,
        max_entries: int = service.STATE_MAX_ENTRIES,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert or update an event fingerprint, returning (record, first_observation)."""
        current = now or datetime.now(service.CHINA_TIMEZONE)
        if current.tzinfo is None:
            current = current.replace(tzinfo=service.CHINA_TIMEZONE)
        timestamp_str = current.astimezone(service.CHINA_TIMEZONE).isoformat(
            timespec="seconds"
        )
        epoch = current.astimezone(timezone.utc).timestamp()
        fingerprint = service.event_fingerprint(event)
        category = str(
            event.get("category")
            if isinstance(event, Mapping)
            else getattr(event, "category", "")
            or ""
        )

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT first_seen_at, dispatchable
                FROM seen_events
                WHERE fingerprint = ?
                """,
                (fingerprint,),
            ) as cursor:
                existing = await cursor.fetchone()

            first_observation = existing is None
            first_seen_at = timestamp_str if existing is None else str(existing["first_seen_at"])
            effective_dispatchable = (
                bool(dispatchable) if existing is None else bool(existing["dispatchable"])
            )

            await conn.execute(
                """
                INSERT INTO seen_events (
                    fingerprint, category, first_seen_at, last_seen_at,
                    last_seen_epoch, dispatchable
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    category = excluded.category,
                    last_seen_at = excluded.last_seen_at,
                    last_seen_epoch = excluded.last_seen_epoch
                """,
                (
                    fingerprint,
                    category,
                    first_seen_at,
                    timestamp_str,
                    epoch,
                    1 if effective_dispatchable else 0,
                ),
            )
            await self._prune_locked(
                conn,
                now=current,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            await conn.commit()

        return (
            {
                "fingerprint": fingerprint,
                "category": category,
                "first_seen_at": first_seen_at,
                "last_seen_at": timestamp_str,
                "last_seen_epoch": epoch,
                "dispatchable": effective_dispatchable,
            },
            first_observation,
        )

    async def import_legacy_mapping(
        self,
        legacy_mapping: Mapping[str, Any] | None,
        *,
        retention_days: int = service.STATE_RETENTION_DAYS,
        max_entries: int = service.STATE_MAX_ENTRIES,
        now: datetime | None = None,
    ) -> int:
        """Migrate legacy KV ``seen_events_v1`` dict entries into SQLite."""
        if not isinstance(legacy_mapping, Mapping) or not legacy_mapping:
            return 0
        current = now or datetime.now(service.CHINA_TIMEZONE)
        if current.tzinfo is None:
            current = current.replace(tzinfo=service.CHINA_TIMEZONE)

        rows: list[tuple[str, str, str, str, float, int]] = []
        for raw_fp, raw_record in legacy_mapping.items():
            if not isinstance(raw_record, Mapping):
                continue
            fp = str(raw_record.get("fingerprint") or raw_fp or "").strip()
            if not fp:
                continue
            last_dt = self._parse_timestamp(
                raw_record.get("last_seen_at") or raw_record.get("first_seen_at"),
                current,
            )
            first_dt = self._parse_timestamp(
                raw_record.get("first_seen_at") or raw_record.get("last_seen_at"),
                last_dt,
            )
            rows.append(
                (
                    fp,
                    str(raw_record.get("category") or ""),
                    first_dt.astimezone(service.CHINA_TIMEZONE).isoformat(timespec="seconds"),
                    last_dt.astimezone(service.CHINA_TIMEZONE).isoformat(timespec="seconds"),
                    last_dt.astimezone(timezone.utc).timestamp(),
                    1 if bool(raw_record.get("dispatchable", False)) else 0,
                )
            )

        if not rows:
            return 0

        async with self._lock:
            conn = self._require_conn()
            await conn.executemany(
                """
                INSERT INTO seen_events (
                    fingerprint, category, first_seen_at, last_seen_at,
                    last_seen_epoch, dispatchable
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    last_seen_at = CASE
                        WHEN excluded.last_seen_epoch > seen_events.last_seen_epoch
                        THEN excluded.last_seen_at
                        ELSE seen_events.last_seen_at
                    END,
                    last_seen_epoch = MAX(seen_events.last_seen_epoch, excluded.last_seen_epoch)
                """,
                rows,
            )
            await self._prune_locked(
                conn,
                now=current,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            await conn.commit()
        return len(rows)

    async def prune(
        self,
        *,
        retention_days: int = service.STATE_RETENTION_DAYS,
        max_entries: int = service.STATE_MAX_ENTRIES,
        now: datetime | None = None,
    ) -> int:
        """Delete expired rows (TTL) and enforce max_entries cap."""
        current = now or datetime.now(service.CHINA_TIMEZONE)
        if current.tzinfo is None:
            current = current.replace(tzinfo=service.CHINA_TIMEZONE)
        async with self._lock:
            conn = self._require_conn()
            deleted = await self._prune_locked(
                conn,
                now=current,
                retention_days=retention_days,
                max_entries=max_entries,
            )
            await conn.commit()
        return deleted

    async def _prune_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        now: datetime,
        retention_days: int,
        max_entries: int,
    ) -> int:
        days = max(1, int(retention_days or service.STATE_RETENTION_DAYS))
        cap = max(1, int(max_entries or service.STATE_MAX_ENTRIES))
        cutoff_epoch = (now.astimezone(timezone.utc) - timedelta(days=days)).timestamp()

        total_deleted = 0
        cursor = await conn.execute(
            "DELETE FROM seen_events WHERE last_seen_epoch < ?",
            (cutoff_epoch,),
        )
        total_deleted += max(0, cursor.rowcount or 0)

        cursor = await conn.execute(
            """
            DELETE FROM seen_events
            WHERE fingerprint NOT IN (
                SELECT fingerprint
                FROM seen_events
                ORDER BY last_seen_epoch DESC
                LIMIT ?
            )
            """,
            (cap,),
        )
        total_deleted += max(0, cursor.rowcount or 0)
        return total_deleted

    async def count(self) -> int:
        """Return the number of stored seen-event records."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("SELECT COUNT(*) FROM seen_events") as cursor:
                row = await cursor.fetchone()
        return int(row[0]) if row else 0


__all__ = ["SeenEventsStore"]
