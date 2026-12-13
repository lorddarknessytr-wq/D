"""Regression test for the YouTube dependency/version contract in Actions."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
YT_DLP_COMMIT = "886098f1a983c3224469f9a56cfb92d7cb4fab99"
YT_DLP_VERSION = "2026.12.12"


def test_requirements_pin_the_verified_yt_dlp_commit() -> None:
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert YT_DLP_COMMIT in requirements
    assert "@feat/youtube/sabr" not in requirements


def test_active_workflows_check_the_version_from_the_pinned_commit() -> None:
    workflow_paths = (
        ROOT / ".github/workflows/telegram-bot.yml",
        ROOT / ".github/workflows/youtube-download.yml",
    )
    for path in workflow_paths:
        content = path.read_text(encoding="utf-8")
        assert f"assert m.version('yt-dlp') == '{YT_DLP_VERSION}'" in content
        assert "assert m.version('yt-dlp') == '2026.12.06'" not in content
