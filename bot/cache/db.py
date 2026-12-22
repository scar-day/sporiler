from __future__ import annotations

import json
import time
from pathlib import Path

import aiosqlite

from bot.models import CachedTrack, TrackInfo


class TrackCacheDB:
    """Async SQLite cache storing Telegram file_id mappings, metadata, and history."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                track_key TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                file_unique_id TEXT NOT NULL,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                duration_s INTEGER NOT NULL DEFAULT 0,
                cover_url TEXT,
                spotify_url TEXT,
                yt_video_id TEXT,
                isrc TEXT,
                hit_count INTEGER NOT NULL DEFAULT 0,
                is_explicit INTEGER NOT NULL DEFAULT 0,
                is_clean INTEGER NOT NULL DEFAULT 0,
                year TEXT NOT NULL DEFAULT '',
                genre TEXT NOT NULL DEFAULT '',
                views TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                last_used_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks(isrc) WHERE isrc IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_tracks_yt_id ON tracks(yt_video_id) WHERE yt_video_id IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_tracks_hits ON tracks(hit_count DESC, last_used_at DESC);

            CREATE TABLE IF NOT EXISTS track_meta (
                track_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_history (
                user_id INTEGER NOT NULL,
                track_key TEXT NOT NULL,
                played_at REAL NOT NULL,
                PRIMARY KEY (user_id, track_key)
            );

            CREATE INDEX IF NOT EXISTS idx_user_history_recent
                ON user_history(user_id, played_at DESC);
            """
        )
        # Safe lightweight migration for existing DBs created before rich metadata columns
        async with conn.execute("PRAGMA table_info(tracks)") as cur:
            existing_cols = {row["name"] for row in await cur.fetchall()}
        migrations = {
            "is_explicit": "ALTER TABLE tracks ADD COLUMN is_explicit INTEGER NOT NULL DEFAULT 0",
            "is_clean": "ALTER TABLE tracks ADD COLUMN is_clean INTEGER NOT NULL DEFAULT 0",
            "year": "ALTER TABLE tracks ADD COLUMN year TEXT NOT NULL DEFAULT ''",
            "genre": "ALTER TABLE tracks ADD COLUMN genre TEXT NOT NULL DEFAULT ''",
            "views": "ALTER TABLE tracks ADD COLUMN views TEXT NOT NULL DEFAULT ''",
        }
        for col, ddl in migrations.items():
            if col not in existing_cols:
                await conn.execute(ddl)
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("TrackCacheDB is not connected")
        return self._conn

    @staticmethod
    def _row_to_cached(row: aiosqlite.Row) -> CachedTrack:
        return CachedTrack(
            track_key=row["track_key"],
            file_id=row["file_id"],
            file_unique_id=row["file_unique_id"],
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            duration_s=row["duration_s"],
            cover_url=row["cover_url"],
            spotify_url=row["spotify_url"],
            yt_video_id=row["yt_video_id"],
            isrc=row["isrc"],
            hit_count=row["hit_count"],
            is_explicit=bool(row["is_explicit"]),
            is_clean=bool(row["is_clean"]),
            year=row["year"] or "",
            genre=row["genre"] or "",
            views=row["views"] or "",
        )

    async def get_cached(
        self,
        track_key: str,
        *,
        isrc: str | None = None,
        yt_video_id: str | None = None,
        increment_hit: bool = False,
    ) -> CachedTrack | None:
        """Lookup cached track by exact key, then ISRC, then YouTube video ID."""
        row = None
        async with self.conn.execute(
            "SELECT * FROM tracks WHERE track_key = ? LIMIT 1", (track_key,)
        ) as cur:
            row = await cur.fetchone()

        if row is None and isrc:
            async with self.conn.execute(
                "SELECT * FROM tracks WHERE isrc = ? LIMIT 1", (isrc,)
            ) as cur:
                row = await cur.fetchone()

        if row is None and yt_video_id:
            async with self.conn.execute(
                "SELECT * FROM tracks WHERE yt_video_id = ? LIMIT 1", (yt_video_id,)
            ) as cur:
                row = await cur.fetchone()

        if row is None:
            return None

        cached = self._row_to_cached(row)
        if increment_hit:
            await self.conn.execute(
                "UPDATE tracks SET hit_count = hit_count + 1, last_used_at = ? WHERE track_key = ?",
                (time.time(), cached.track_key),
            )
            await self.conn.commit()
        return cached

    async def get_cached_keys(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        placeholders = ",".join("?" for _ in keys)
        async with self.conn.execute(
            f"SELECT track_key FROM tracks WHERE track_key IN ({placeholders})", keys
        ) as cur:
            rows = await cur.fetchall()
        return {row["track_key"] for row in rows}

    async def save_cached(
        self,
        track: TrackInfo,
        *,
        file_id: str,
        file_unique_id: str,
        yt_video_id: str | None = None,
    ) -> CachedTrack:
        now = time.time()
        resolved_yt = yt_video_id or track.yt_video_id
        await self.conn.execute(
            """
            INSERT INTO tracks (
                track_key, file_id, file_unique_id, title, artist, album,
                duration_s, cover_url, spotify_url, yt_video_id, isrc,
                hit_count, is_explicit, is_clean, year, genre, views,
                created_at, last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(track_key) DO UPDATE SET
                file_id = excluded.file_id,
                file_unique_id = excluded.file_unique_id,
                title = excluded.title,
                artist = excluded.artist,
                album = excluded.album,
                duration_s = excluded.duration_s,
                cover_url = excluded.cover_url,
                spotify_url = excluded.spotify_url,
                yt_video_id = COALESCE(excluded.yt_video_id, tracks.yt_video_id),
                isrc = COALESCE(excluded.isrc, tracks.isrc),
                is_explicit = MAX(tracks.is_explicit, excluded.is_explicit),
                is_clean = MAX(tracks.is_clean, excluded.is_clean),
                year = CASE WHEN excluded.year != '' THEN excluded.year ELSE tracks.year END,
                genre = CASE WHEN excluded.genre != '' THEN excluded.genre ELSE tracks.genre END,
                views = CASE WHEN excluded.views != '' THEN excluded.views ELSE tracks.views END,
                hit_count = tracks.hit_count + 1,
                last_used_at = excluded.last_used_at
            """,
            (
                track.key,
                file_id,
                file_unique_id,
                track.title,
                track.artist,
                track.album,
                track.duration_s,
                track.cover_url,
                track.spotify_url,
                resolved_yt,
                track.isrc,
                int(track.is_explicit),
                int(track.is_clean),
                track.year,
                track.genre,
                track.views,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return CachedTrack(
            track_key=track.key,
            file_id=file_id,
            file_unique_id=file_unique_id,
            title=track.title,
            artist=track.artist,
            album=track.album,
            duration_s=track.duration_s,
            cover_url=track.cover_url,
            spotify_url=track.spotify_url,
            yt_video_id=resolved_yt,
            isrc=track.isrc,
            hit_count=1,
            is_explicit=track.is_explicit,
            is_clean=track.is_clean,
            year=track.year,
            genre=track.genre,
            views=track.views,
        )

    async def save_track_meta_batch(self, tracks: list[TrackInfo]) -> None:
        if not tracks:
            return
        now = time.time()
        await self.conn.executemany(
            """
            INSERT INTO track_meta (track_key, payload_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(track_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            [(t.key, json.dumps(t.to_dict(), ensure_ascii=False), now) for t in tracks],
        )
        await self.conn.commit()

    async def get_track_meta(self, track_key: str) -> TrackInfo | None:
        async with self.conn.execute(
            "SELECT payload_json FROM track_meta WHERE track_key = ? LIMIT 1",
            (track_key,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return TrackInfo.from_dict(json.loads(row["payload_json"]))

    async def record_history(self, user_id: int, track_key: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO user_history (user_id, track_key, played_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, track_key) DO UPDATE SET played_at = excluded.played_at
            """,
            (user_id, track_key, time.time()),
        )
        await self.conn.commit()

    async def get_user_recent(self, user_id: int, limit: int = 10) -> list[CachedTrack]:
        async with self.conn.execute(
            """
            SELECT t.* FROM user_history h
            JOIN tracks t ON t.track_key = h.track_key
            WHERE h.user_id = ?
            ORDER BY h.played_at DESC
            LIMIT ?
            """,
            (user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_cached(r) for r in rows]

    async def get_popular(self, limit: int = 10) -> list[CachedTrack]:
        async with self.conn.execute(
            """
            SELECT * FROM tracks
            ORDER BY hit_count DESC, last_used_at DESC
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [self._row_to_cached(r) for r in rows]

    async def get_stats(self) -> dict[str, int]:
        async with self.conn.execute(
            "SELECT COUNT(*) AS total_tracks, COALESCE(SUM(hit_count), 0) AS total_plays FROM tracks"
        ) as cur:
            row = await cur.fetchone()
        async with self.conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS total_users FROM user_history"
        ) as cur:
            urow = await cur.fetchone()
        return {
            "total_tracks": int(row["total_tracks"]) if row else 0,
            "total_plays": int(row["total_plays"]) if row else 0,
            "total_users": int(urow["total_users"]) if urow else 0,
        }
