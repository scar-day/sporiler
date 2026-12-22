from __future__ import annotations

import html
import re
import unicodedata

from typing import Literal

# Matches open.spotify.com/[intl-xx/](track|album|playlist)/<id> or spotify:(track|album|playlist):<id>
_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(track|album|playlist)/"
    r"|spotify:(track|album|playlist):)"
    r"([A-Za-z0-9]{22})",
    re.IGNORECASE,
)

# Matches youtube.com/watch?v=..., youtu.be/..., music.youtube.com/watch?v=..., shorts/...
_YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?[^\s]*v=|shorts/|embed/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})",
    re.IGNORECASE,
)

_YT_FLAG_RE = re.compile(r"(?:^|\s)(?:--youtube|--yt|-yt)(?=\s|$)", re.IGNORECASE)
_LYRICS_FLAG_RE = re.compile(r"(?:^|\s)(?:--lyrics|--lyric|--txt)(?=\s|$)", re.IGNORECASE)
_LRC_FLAG_RE = re.compile(r"(?:^|\s)(?:--lrc|--synced)(?=\s|$)", re.IGNORECASE)

_NON_ALNUM_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES_RE = re.compile(r"\s+")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_TOPIC_SUFFIX_RE = re.compile(r"\s*[-–—]\s*topic$", re.IGNORECASE)
_ARTIST_NOISE_SUFFIX_RE = re.compile(r"\s*(?:official|vevo|music|channel)$", re.IGNORECASE)
_TITLE_SEP_RE = re.compile(r"^(.+?)\s*(?:[-–—|]|:)\s+(.+)$")


def extract_year(raw: str | int | None) -> str:
    if raw is None:
        return ""
    match = _YEAR_RE.search(str(raw))
    return match.group(1) if match else ""


def format_views(count: int | float | str | None) -> str:
    if count is None or count == "":
        return ""
    if isinstance(count, str):
        cleaned = count.strip()
        # Already formatted by YT Music (e.g. "1.6B", "450K", "12M")
        if re.match(r"^\d+(?:\.\d+)?[KMB]$", cleaned, re.IGNORECASE):
            return cleaned.upper()
        try:
            num = float(cleaned.replace(",", "").replace(" ", ""))
        except ValueError:
            return ""
    else:
        num = float(count)
    if num <= 0:
        return ""
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.1f}B".replace(".0B", "B")
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M".replace(".0M", "M")
    if num >= 1_000:
        return f"{num / 1_000:.1f}K".replace(".0K", "K")
    return str(int(num))


def format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "0:00"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_duration_str(raw: str | None) -> int:
    if not raw:
        return 0
    parts = raw.strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 1:
        return nums[0]
    return 0


_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def format_ms(ms: float) -> str:
    if ms < 1000:
        return f"{ms:.0f}ms"
    return f"{ms / 1000:.2f}s"


def escape_html(text: str) -> str:
    return html.escape(text, quote=True)


def safe_filename(text: str, max_len: int = 80) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", text).strip(" ._")
    if not cleaned:
        cleaned = "track"
    return cleaned[:max_len]


def extract_spotify_url(text: str) -> tuple[str, str] | None:
    """Return ('track' | 'album' | 'playlist', spotify_id) if found in text."""
    match = _SPOTIFY_URL_RE.search(text.strip())
    if not match:
        return None
    kind = (match.group(1) or match.group(2)).lower()
    spotify_id = match.group(3)
    return kind, spotify_id


def extract_youtube_id(text: str) -> str | None:
    """Return 11-char YouTube video ID if a YouTube URL is present in text."""
    match = _YOUTUBE_URL_RE.search(text.strip())
    return match.group(1) if match else None


def parse_search_flags(
    raw_query: str,
) -> tuple[str, Literal["default", "youtube", "lyrics", "lrc"]]:
    """Extract CLI-style mode flags (--youtube/--yt, --lyrics/--txt, --lrc) from query text."""
    if _LRC_FLAG_RE.search(raw_query):
        cleaned = _LRC_FLAG_RE.sub(" ", raw_query)
        return _SPACES_RE.sub(" ", cleaned).strip(), "lrc"
    if _LYRICS_FLAG_RE.search(raw_query):
        cleaned = _LYRICS_FLAG_RE.sub(" ", raw_query)
        return _SPACES_RE.sub(" ", cleaned).strip(), "lyrics"
    if _YT_FLAG_RE.search(raw_query):
        cleaned = _YT_FLAG_RE.sub(" ", raw_query)
        return _SPACES_RE.sub(" ", cleaned).strip(), "youtube"
    return raw_query.strip(), "default"


def format_lyrics_html(title_line: str, body: str, *, synced: bool = False, limit: int = 4050) -> str:
    """Format lyrics safely as HTML within Telegram's 4096-char message limit."""
    header = f"📝 <b>{escape_html(title_line)}</b>\n\n"
    suffix = "\n…"
    wrapper_len = len("<pre></pre>") if synced else 0
    budget = max(100, limit - len(header) - wrapper_len)

    # Escape first on slices so HTML entities never break mid-tag
    text = body.strip()
    escaped = escape_html(text)
    if len(escaped) > budget:
        cut = escaped.rfind("\n", 0, budget - len(suffix))
        if cut <= 0:
            cut = budget - len(suffix)
        escaped = escaped[:cut].rstrip() + suffix
        # Avoid cutting inside an HTML entity like &amp;
        amp = escaped.rfind("&")
        semi = escaped.rfind(";")
        if amp > semi and amp > len(escaped) - 8:
            escaped = escaped[:amp].rstrip() + suffix

    if synced:
        return f"{header}<pre>{escaped}</pre>"
    return f"{header}{escaped}"


def normalize_text(text: str) -> str:
    """Lowercase, strip accents and punctuation for fuzzy matching."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = stripped.lower()
    lowered = _NON_ALNUM_RE.sub(" ", lowered)
    return _SPACES_RE.sub(" ", lowered).strip()


def clean_artist_title(artist: str, title: str) -> tuple[str, str]:
    """Strip YouTube '- Topic' suffix and duplicate artist prefix from title.

    Example: ('Sewerslvt', 'Sewerslvt - Oni') -> ('Sewerslvt', 'Oni')
             ('Artist - Topic', 'Artist — Track') -> ('Artist', 'Track')
    """
    clean_artist = _TOPIC_SUFFIX_RE.sub("", (artist or "").strip()).strip()
    clean_title = (title or "").strip()
    if not clean_artist or not clean_title:
        return clean_artist, clean_title

    match = _TITLE_SEP_RE.match(clean_title)
    if match:
        prefix, rest = match.group(1).strip(), match.group(2).strip()
        if rest:
            prefix_norm = normalize_text(prefix)
            artist_norm = normalize_text(clean_artist)
            primary_artist_norm = normalize_text(clean_artist.split(",")[0])
            stripped_artist_norm = normalize_text(_ARTIST_NOISE_SUFFIX_RE.sub("", clean_artist))
            prefix_compact = prefix_norm.replace(" ", "")
            artist_compact = artist_norm.replace(" ", "")
            stripped_compact = stripped_artist_norm.replace(" ", "")

            is_dup = prefix_norm and (
                prefix_norm == artist_norm
                or prefix_norm == primary_artist_norm
                or (stripped_artist_norm and prefix_norm == stripped_artist_norm)
                or (artist_compact and prefix_compact == artist_compact)
                or (stripped_compact and prefix_compact == stripped_compact)
            )
            if is_dup:
                clean_title = rest
                # Keep the prettier artist casing from the video title when artist had VEVO/etc.
                if stripped_artist_norm and stripped_artist_norm != artist_norm:
                    clean_artist = prefix

    return clean_artist, clean_title
