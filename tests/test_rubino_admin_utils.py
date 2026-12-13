from src.rubino_admin_utils import channel_identifiers, youtube_video_id


def test_youtube_watch_short_and_live_urls():
    video_id = "a_ubfDu-kEg"
    assert youtube_video_id(f"https://www.youtube.com/watch?v={video_id}") == video_id
    assert youtube_video_id(f"https://youtu.be/{video_id}") == video_id
    assert youtube_video_id(f"https://youtube.com/shorts/{video_id}") == video_id
    assert youtube_video_id(f"https://m.youtube.com/live/{video_id}") == video_id


def test_youtube_parser_rejects_lookalike_hosts_and_invalid_ids():
    assert youtube_video_id("https://youtube.com.evil.invalid/watch?v=a_ubfDu-kEg") is None
    assert youtube_video_id("https://example.com/watch?v=a_ubfDu-kEg") is None
    assert youtube_video_id("https://youtube.com/watch?v=short") is None
    assert youtube_video_id("ftp://youtube.com/watch?v=a_ubfDu-kEg") is None


def test_channel_identifiers_include_platform_and_local_ids():
    channel = {
        "id": "local-123",
        "channel_id": "UC5Mh7pyEugsGMEXvtz2cMCw",
        "reference": "UC5Mh7pyEugsGMEXvtz2cMCw",
        "handle": "@Barbariio",
    }
    ids = channel_identifiers(channel)
    assert "local-123" in ids
    assert "UC5Mh7pyEugsGMEXvtz2cMCw" in ids
    assert "@Barbariio" in ids
