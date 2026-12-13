from unittest.mock import patch

from src import youtube_channels


def test_channel_playlist_skips_unavailable_entries_without_aborting():
    captured = {}
    channel_id = "UC1234567890123456789012"

    def fake_ytdlp(url, *, download, extra_options):
        captured.update(extra_options or {})
        return {
            "channel_id": channel_id,
            "channel": "Example Channel",
            "entries": [None, {"id": "available-video"}],
        }

    with (
        patch.object(youtube_channels, "_parse_channel_reference", return_value=(None, "example")),
        patch.object(youtube_channels, "_KNOWN_HANDLE_CHANNEL_IDS", {}),
        patch.object(youtube_channels, "_run_ytdlp", side_effect=fake_ytdlp),
        patch.object(youtube_channels, "_channel_id_from_page", return_value=channel_id),
    ):
        result = youtube_channels._extract_channel("@example", limit=50)

    assert captured["ignoreerrors"] is True
    assert [entry["id"] for entry in result["entries"]] == ["available-video"]


def test_typographic_unavailable_message_is_classified_as_permanent():
    error = RuntimeError("ERROR: [youtube] SAAhucI4pbk: Video unavailable. This content isn’t available.")
    assert youtube_channels._is_permanently_unavailable_video_error(error)
