from bot.models import TrackInfo
from bot.services.matcher import CandidateTrack, pick_best_candidate, score_candidate


def test_prefers_official_song_over_karaoke_and_live() -> None:
    target = TrackInfo(
        key="sp:123",
        title="Blinding Lights",
        artist="The Weeknd",
        duration_s=200,
    )
    official = CandidateTrack(
        video_id="vid_official",
        title="Blinding Lights",
        artist="The Weeknd",
        duration_s=201,
        result_type="song",
        channel="The Weeknd - Topic",
    )
    karaoke = CandidateTrack(
        video_id="vid_karaoke",
        title="Blinding Lights (Karaoke Version)",
        artist="Karaoke Star",
        duration_s=200,
        result_type="video",
        channel="Karaoke Star",
    )
    live = CandidateTrack(
        video_id="vid_live",
        title="Blinding Lights (Live at Wembley)",
        artist="The Weeknd",
        duration_s=260,
        result_type="video",
        channel="The Weeknd",
    )

    best = pick_best_candidate(target, [karaoke, live, official])
    assert best is not None
    assert best.video_id == "vid_official"
    assert score_candidate(target, official) > score_candidate(target, karaoke)
    assert score_candidate(target, official) > score_candidate(target, live)


def test_allows_remix_when_target_is_remix() -> None:
    target = TrackInfo(
        key="sp:456",
        title="Blinding Lights (Remix)",
        artist="The Weeknd, ROSALIA",
        duration_s=216,
    )
    remix = CandidateTrack(
        video_id="vid_remix",
        title="Blinding Lights (Remix)",
        artist="The Weeknd, ROSALIA",
        duration_s=216,
        result_type="song",
    )
    original = CandidateTrack(
        video_id="vid_orig",
        title="Blinding Lights",
        artist="The Weeknd",
        duration_s=200,
        result_type="song",
    )
    best = pick_best_candidate(target, [original, remix])
    assert best is not None
    assert best.video_id == "vid_remix"
