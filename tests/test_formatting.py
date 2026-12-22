from bot.utils.formatting import (
    clean_artist_title,
    escape_html,
    extract_spotify_url,
    extract_year,
    extract_youtube_id,
    format_duration,
    format_lyrics_html,
    format_ms,
    format_views,
    normalize_text,
    parse_duration_str,
    parse_search_flags,
    safe_filename,
)


def test_format_duration() -> None:
    assert format_duration(0) == "0:00"
    assert format_duration(65) == "1:05"
    assert format_duration(3723) == "1:02:03"


def test_parse_duration_str() -> None:
    assert parse_duration_str("3:45") == 225
    assert parse_duration_str("1:02:03") == 3723
    assert parse_duration_str("") == 0
    assert parse_duration_str("bad") == 0


def test_format_ms() -> None:
    assert format_ms(240.4) == "240ms"
    assert format_ms(1850) == "1.85s"


def test_extract_spotify_url() -> None:
    assert extract_spotify_url("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b?si=abc") == (
        "track",
        "0VjIjW4GlUZAMYd2vXMi3b",
    )
    assert extract_spotify_url(
        "https://open.spotify.com/intl-ru/album/4yP0hdKOZPNshxUOjY0cZj"
    ) == ("album", "4yP0hdKOZPNshxUOjY0cZj")
    assert extract_spotify_url("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M") == (
        "playlist",
        "37i9dQZF1DXcBWIGoYBM5M",
    )
    assert extract_spotify_url("just a normal search query") is None


def test_normalize_text() -> None:
    assert normalize_text("Café (Official Video)!") == "cafe official video"


def test_safe_filename_and_escape() -> None:
    assert "/" not in safe_filename("AC/DC: Back*In?Black")
    assert escape_html("<b>&") == "&lt;b&gt;&amp;"


def test_parse_search_flags() -> None:
    assert parse_search_flags("--youtube Sewerslvt Newlove") == ("Sewerslvt Newlove", "youtube")
    assert parse_search_flags("Sewerslvt Newlove --youtube") == ("Sewerslvt Newlove", "youtube")
    assert parse_search_flags("ambient mix --yt") == ("ambient mix", "youtube")
    assert parse_search_flags("-yt ost") == ("ost", "youtube")
    assert parse_search_flags("--youtube") == ("", "youtube")
    assert parse_search_flags("normal query") == ("normal query", "default")
    assert parse_search_flags("my-yt song") == ("my-yt song", "default")
    assert parse_search_flags("--lyrics humble") == ("humble", "lyrics")
    assert parse_search_flags("humble --txt") == ("humble", "lyrics")
    assert parse_search_flags("--lrc humble") == ("humble", "lrc")


def test_format_lyrics_html() -> None:
    short = format_lyrics_html("Artist - Song", "line 1\nline 2")
    assert "<b>Artist - Song</b>" in short
    assert "line 1\nline 2" in short

    synced = format_lyrics_html("Artist - Song", "[00:01.00] hi", synced=True)
    assert "<pre>[00:01.00] hi</pre>" in synced

    long_body = "\n".join(f"line {i} text" for i in range(500))
    truncated = format_lyrics_html("Artist - Song", long_body, limit=500)
    assert len(truncated) <= 500
    assert truncated.endswith("…")


def test_extract_youtube_id() -> None:
    assert extract_youtube_id("https://www.youtube.com/watch?v=9KMYttc_CDQ") == "9KMYttc_CDQ"
    assert extract_youtube_id("https://youtu.be/9KMYttc_CDQ?si=abc123") == "9KMYttc_CDQ"
    assert extract_youtube_id("https://music.youtube.com/watch?v=9KMYttc_CDQ&list=RD") == "9KMYttc_CDQ"
    assert extract_youtube_id("https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b") is None


def test_clean_artist_title() -> None:
    assert clean_artist_title("Sewerslvt", "Sewerslvt - Oni") == ("Sewerslvt", "Oni")
    assert clean_artist_title("Sewerslvt - Topic", "Newlove") == ("Sewerslvt", "Newlove")
    assert clean_artist_title("Sewerslvt - Topic", "Sewerslvt — Oni") == ("Sewerslvt", "Oni")
    assert clean_artist_title("TheWeekndVEVO", "The Weeknd - Blinding Lights") == (
        "The Weeknd",
        "Blinding Lights",
    )
    assert clean_artist_title("Sewerslvt", "sewerslvt: Oni") == ("Sewerslvt", "Oni")
    assert clean_artist_title("Pink Floyd", "Shine On - Part 1") == (
        "Pink Floyd",
        "Shine On - Part 1",
    )
    assert clean_artist_title("Sewerslvt", "Sewerslvt") == ("Sewerslvt", "Sewerslvt")
    assert clean_artist_title("Artist A, Artist B", "Artist A - Track") == (
        "Artist A, Artist B",
        "Track",
    )


def test_extract_year_and_format_views() -> None:
    assert extract_year("2017-03-30T12:00:00Z") == "2017"
    assert extract_year(2024) == "2024"
    assert extract_year(None) == ""
    assert format_views(1_600_000_000) == "1.6B"
    assert format_views(2_000_000) == "2M"
    assert format_views(14_500) == "14.5K"
    assert format_views("1.6b") == "1.6B"
    assert format_views(None) == ""


def test_explicit_badge_prefix() -> None:
    from bot.models import TrackInfo

    t = TrackInfo(key="yt:abc", title="HUMBLE.", artist="Kendrick Lamar", duration_s=177, is_explicit=True)
    assert t.title_with_badge == "🅴 HUMBLE."
    assert t.display_title == "🅴 Kendrick Lamar - HUMBLE."
