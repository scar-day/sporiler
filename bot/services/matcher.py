from __future__ import annotations

from dataclasses import dataclass

from bot.models import TrackInfo
from bot.utils.formatting import normalize_text

# Keywords that strongly indicate a non-original version unless requested by the original title
_UNWANTED_KEYWORDS = (
    "karaoke",
    "cover",
    "instrumental",
    "8d",
    "8d audio",
    "slowed",
    "reverb",
    "nightcore",
    "sped up",
    "speed up",
    "tribute",
    "ringtone",
    "tutorial",
    "reaction",
    "live",
    "acoustic",
    "remix",
    "mashup",
    "piano version",
    "lo fi",
    "lofi",
    "loop",
    "1 hour",
    "bass boosted",
)


@dataclass(frozen=True, slots=True)
class CandidateTrack:
    video_id: str
    title: str
    artist: str
    duration_s: int
    result_type: str = "song"  # "song" | "video"
    is_explicit: bool = False
    channel: str = ""


def _token_overlap(expected: str, actual: str) -> float:
    exp_tokens = set(normalize_text(expected).split())
    act_tokens = set(normalize_text(actual).split())
    if not exp_tokens or not act_tokens:
        return 0.0
    common = exp_tokens & act_tokens
    # Recall-weighted overlap (handles extra suffixes like "feat. X" or "(Official Audio)")
    recall = len(common) / len(exp_tokens)
    precision = len(common) / len(act_tokens)
    return 0.7 * recall + 0.3 * precision


def score_candidate(target: TrackInfo, candidate: CandidateTrack) -> float:
    """Return a match score (higher is better). Threshold >= 40 is considered reliable."""
    score = 0.0

    # 1. Result type preference: YT Music "song" entries are almost always official audio
    if candidate.result_type == "song":
        score += 25.0
    elif candidate.result_type == "video":
        score += 5.0

    # 2. Title similarity
    target_title_norm = normalize_text(target.title)
    cand_title_norm = normalize_text(candidate.title)
    if target_title_norm and cand_title_norm:
        if target_title_norm == cand_title_norm:
            score += 45.0
        elif target_title_norm in cand_title_norm:
            score += 32.0
        else:
            score += 40.0 * _token_overlap(target.title, candidate.title)

    # 3. Artist similarity (check primary artist + full artist string)
    combined_cand_artist = f"{candidate.artist} {candidate.channel}".strip()
    if target.artist and combined_cand_artist:
        primary_artist = target.artist.split(",")[0].strip()
        primary_norm = normalize_text(primary_artist)
        cand_artist_norm = normalize_text(combined_cand_artist)
        if primary_norm and primary_norm in cand_artist_norm:
            score += 30.0
        else:
            score += 25.0 * _token_overlap(target.artist, combined_cand_artist)

    # 4. Duration proximity - strongest signal to distinguish studio version from live/edits
    if target.duration_s > 0 and candidate.duration_s > 0:
        diff = abs(target.duration_s - candidate.duration_s)
        if diff <= 2:
            score += 35.0
        elif diff <= 5:
            score += 25.0
        elif diff <= 10:
            score += 12.0
        elif diff <= 20:
            score -= 5.0
        elif diff <= 45:
            score -= 25.0
        else:
            score -= 50.0

    # 5. Penalize unwanted variants (cover, karaoke, slowed, live, remix...) unless target has them
    target_full_norm = normalize_text(f"{target.title} {target.album}")
    cand_full_norm = normalize_text(candidate.title)
    for kw in _UNWANTED_KEYWORDS:
        if kw in cand_full_norm and kw not in target_full_norm:
            score -= 35.0

    # 6. Bonus for official "Topic" channel or "Official Audio"
    channel_lower = candidate.channel.lower()
    if channel_lower.endswith("- topic") or "official audio" in cand_full_norm:
        score += 10.0

    return score


def pick_best_candidate(
    target: TrackInfo, candidates: list[CandidateTrack], min_score: float = 20.0
) -> CandidateTrack | None:
    if not candidates:
        return None
    scored = [(score_candidate(target, c), c) for c in candidates if c.video_id]
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score, best_candidate = scored[0]
    if best_score < min_score:
        return None
    return best_candidate
