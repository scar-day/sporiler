from pathlib import Path

from bot.cache.db import TrackCacheDB
from bot.models import TrackInfo


async def test_cache_roundtrip_and_cross_key_lookup(tmp_path: Path) -> None:
    db = TrackCacheDB(tmp_path / "test.db")
    await db.connect()
    try:
        track = TrackInfo(
            key="sp:0VjIjW4GlUZAMYd2vXMi3b",
            title="Blinding Lights",
            artist="The Weeknd",
            album="After Hours",
            duration_s=200,
            isrc="USUG11904206",
            yt_video_id="fHI8X4OXluQ",
            source="spotify",
            is_explicit=True,
            year="2020",
            genre="Synth-pop",
            views="1.2B",
        )
        await db.save_track_meta_batch([track])
        meta = await db.get_track_meta(track.key)
        assert meta is not None
        assert meta.title == "Blinding Lights"

        await db.save_cached(
            track,
            file_id="CQACAgIAAxkBAAI...",
            file_unique_id="AgAD_unique",
            yt_video_id="fHI8X4OXluQ",
        )
        await db.record_history(42, track.key)

        # Lookup by exact key
        by_key = await db.get_cached(track.key)
        assert by_key is not None
        assert by_key.file_id == "CQACAgIAAxkBAAI..."
        assert by_key.is_explicit is True
        assert by_key.year == "2020"
        assert by_key.genre == "Synth-pop"
        assert by_key.views == "1.2B"

        # Cross-lookup by ISRC from another provider key
        by_isrc = await db.get_cached("it:9999", isrc="USUG11904206")
        assert by_isrc is not None
        assert by_isrc.track_key == track.key

        # Cross-lookup by YT video ID
        by_yt = await db.get_cached("yt:fHI8X4OXluQ", yt_video_id="fHI8X4OXluQ")
        assert by_yt is not None
        assert by_yt.track_key == track.key

        recent = await db.get_user_recent(42, limit=5)
        assert len(recent) == 1
        assert recent[0].track_key == track.key

        stats = await db.get_stats()
        assert stats["total_tracks"] == 1
        assert stats["total_users"] == 1
    finally:
        await db.close()
