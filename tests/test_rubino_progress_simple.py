from __future__ import annotations

import sys
import types

owner_stub = types.ModuleType("src.owner")
owner_stub.get_owner_chat_id = lambda: None
sys.modules.setdefault("src.owner", owner_stub)

from src.rubino_progress import render_progress


def test_unknown_internal_state_is_shown_as_in_progress_verification():
    text = render_progress(
        title="ویدیوی اول",
        stages={"rubino_upload": {"percent": 100}},
        current_stage="unknown",
        percent=0,
        detail="",
        next_title="ویدیوی دوم",
    )
    assert "در حال انجام" in text
    assert "بررسی نتیجه انتشار در روبینو" in text
    assert "ویدیوی بعدی در صف: ویدیوی دوم" in text
    assert "نامشخص" not in text
    assert "unknown" not in text


def test_failed_job_is_reported_only_as_failed_with_reason():
    text = render_progress(
        title="ویدیوی خراب",
        stages={"download": {"percent": 35}, "failed": {"percent": 100}},
        current_stage="failed",
        percent=100,
        detail="HTTP 429",
    )
    assert "ناموفق" in text
    assert "ویدیوی خراب" in text
    assert "علت: HTTP 429" in text
    assert "در حال انجام" not in text


def test_success_is_concise_and_keeps_rubino_link():
    text = render_progress(
        title="ویدیوی منتشرشده",
        stages={"rubino_upload": {"percent": 100}},
        current_stage="complete",
        percent=100,
        final={"rubino_url": "https://rubino.example/post/1", "quality": 1920, "publish_mode": "post"},
    )
    assert "آپلود شد" in text
    assert "https://rubino.example/post/1" in text
    assert "کیفیت: 1920p" in text
    assert "شناسه YouTube" not in text


def test_duplicate_is_not_reported_as_uploaded():
    text = render_progress(
        title="ویدیوی تکراری",
        stages={},
        current_stage="duplicate",
        percent=100,
        detail="عنوان قبلاً روی صفحه دیده شد.",
    )
    assert "تکراری" in text
    assert "آپلود شد" not in text



def test_next_queued_title_is_the_next_item_after_current_job():
    from src.rubino_progress import _next_queued_title

    jobs = [
        {"id": "one", "status": "publishing", "title": "ویدیوی اول"},
        {"id": "two", "status": "queued", "title": "ویدیوی دوم"},
        {"id": "three", "status": "queued", "title": "ویدیوی سوم"},
    ]
    assert _next_queued_title(jobs, "one") == "ویدیوی دوم"
