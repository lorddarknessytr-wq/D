from __future__ import annotations

import sys
import types

# Import-only src.owner stub; these tests exercise the pure progress renderer.
owner = types.ModuleType("src.owner")
owner.get_owner_chat_id = lambda: 123456
sys.modules.setdefault("src.owner", owner)

from src.rubino_progress import render_progress, _STAGE_ORDER, _STAGE_LABELS


def test_verification_is_a_separate_final_stage():
    assert _STAGE_ORDER.index("rubino_verify") == _STAGE_ORDER.index("rubino_upload") + 1
    assert "rubino_verify" in _STAGE_LABELS
    rendered = render_progress(
        title="A video",
        stages={
            "runflare_download": {"percent": 100},
            "rubino_preflight": {"percent": 100},
            "rubino_upload": {"percent": 100},
            "rubino_verify": {"percent": 35},
        },
        current_stage="rubino_verify",
        percent=35,
        detail="Checking exact post ID",
    )
    assert "✅ ارسال ویدیو به روبینو" in rendered
    assert "تأیید نهایی انتشار در صفحه روبینو: 35%" in rendered


def test_uncertain_report_never_claims_publish_success_and_shows_returned_id():
    rendered = render_progress(
        title="A video",
        stages={}, current_stage="unknown", percent=0,
        detail="The post is not yet verified",
        final={
            "github_url": "https://github.com/example/repo/blob/main/video.mp4",
            "youtube_url": "https://youtube.com/watch?v=abc123",
            "returned_item_id": "post-77",
            "verification_status": "pending_not_verified",
            "error_type": "RemoteDisconnected",
            "error_detail": "feed lookup failed",
            "publish_attempt_count": 1,
            "account_key": "@page",
            "rate_count": 2,
            "rate_limit": 8,
        },
    )
    assert "نتیجه انتشار نیازمند بررسی است" in rendered
    assert "شناسه برگشتی API: <code>post-77</code>" in rendered
    assert "هنوز تأیید نشده" in rendered
    assert "انتشار در روبینو تأیید شد" not in rendered
    assert "درخواست‌های انتشار این صفحه در ۶ ساعت: 2/8" in rendered


def test_duplicate_report_is_a_terminal_blocked_state():
    rendered = render_progress(
        title="Duplicate video", stages={}, current_stage="duplicate", percent=100,
        detail="Same video already published",
        final={"duplicate_of": "older-job", "youtube_id": "abc123"},
    )
    assert "⛔ انتشار تکراری مسدود شد" in rendered
    assert "مورد مشابه: <code>older-job</code>" in rendered
    assert "شناسه YouTube: <code>abc123</code>" in rendered


def test_error_report_includes_urls_and_real_error_not_generic_success():
    rendered = render_progress(
        title="Upload error", stages={}, current_stage="failed", percent=100,
        detail="No post found after verification",
        final={
            "youtube_url": "https://youtube.com/watch?v=x",
            "error_type": "TypeError", "error_detail": "bad argument",
            "verification_status": "not_verified",
        },
    )
    assert "نوع خطا: TypeError" in rendered
    assert "bad argument" in rendered
    assert "not_verified" not in rendered
    assert "پس از بررسی‌ها تأیید نشد" in rendered
