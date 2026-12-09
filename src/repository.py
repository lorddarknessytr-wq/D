"""Git-backed download indexes and YouTube channel configuration."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
ROOT = Path.cwd()
DOWNLOAD_DIR = ROOT / "downloads"
DOWNLOAD_INDEX = DOWNLOAD_DIR / "data.json"
BOT_CONFIG_PATH = ROOT / "data" / "bot_config.json"
BOT_FILE_PREFIX = (os.getenv("BOT_FILE_PREFIX") or "@TLP_DownloaderBot").strip()
if not BOT_FILE_PREFIX.startswith("@"):
    BOT_FILE_PREFIX = "@" + BOT_FILE_PREFIX
BOT_FILE_PREFIX = re.sub(r"[^@A-Za-z0-9_.-]", "_", BOT_FILE_PREFIX)
_STORAGE_LOCK = threading.RLock()
MAX_GITHUB_FILE_BYTES = 95 * 1024 * 1024


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Tehran"))


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        temp_name = stream.name
    os.replace(temp_name, path)


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else default.copy()
    except FileNotFoundError:
        return default.copy()
    except (OSError, json.JSONDecodeError):
        logger.exception("Could not read JSON file %s", path)
        return default.copy()


def load_download_index() -> dict[str, Any]:
    with _STORAGE_LOCK:
        value = _read_json(DOWNLOAD_INDEX, {"version": 1, "downloads": []})
        if not isinstance(value.get("downloads"), list):
            value["downloads"] = []
        value.setdefault("version", 1)
        return value


def download_counts() -> tuple[int, int]:
    index = load_download_index()
    videos = sum(1 for item in index["downloads"] if item.get("type", "video") == "video")
    audios = sum(1 for item in index["downloads"] if item.get("type") == "audio")
    return videos, audios


def load_bot_config() -> dict[str, Any]:
    default = {"version": 1, "forced_join_channel": None, "channels": []}
    with _STORAGE_LOCK:
        config = _read_json(BOT_CONFIG_PATH, default)
        config.setdefault("version", 1)
        config.setdefault("forced_join_channel", None)
        config.setdefault("channels", [])
        if not isinstance(config["channels"], list):
            config["channels"] = []
        return config


def _git_run(args: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
    )


def commit_current_repo(paths: list[str], message: str) -> tuple[bool, str]:
    """Commit and push selected paths in the current GitHub Actions checkout."""
    if not (ROOT / ".git").exists():
        return False, "محیط فعلی مخزن Git نیست؛ فایل فقط در فضای موقت Runner ذخیره شد."
    try:
        _git_run(["config", "user.name", "github-actions[bot]"])
        _git_run(["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
        add = _git_run(["add", "--", *paths])
        if add.returncode != 0:
            return False, (add.stderr or add.stdout or "git add ناموفق بود")[-700:]
        diff = _git_run(["diff", "--cached", "--quiet"])
        if diff.returncode == 0:
            return True, "تغییری برای Commit وجود نداشت."
        commit = _git_run(["commit", "-m", message])
        if commit.returncode != 0:
            return False, (commit.stderr or commit.stdout or "git commit ناموفق بود")[-700:]
        branch = (os.getenv("GITHUB_REF_NAME") or "").strip()
        if not branch:
            branch_result = _git_run(["branch", "--show-current"])
            branch = branch_result.stdout.strip()
        if not branch:
            return False, "نام شاخه GitHub مشخص نشد؛ Commit محلی انجام شد اما Push نشد."
        push = _git_run(["push", "origin", branch])
        if push.returncode != 0:
            # A manual-download workflow and the long-running bot can append to
            # data.json close together. Rebase once to handle non-conflicting pushes.
            _git_run(["fetch", "origin", branch])
            rebase = _git_run(["rebase", f"origin/{branch}"])
            if rebase.returncode == 0:
                push = _git_run(["push", "origin", branch])
            else:
                _git_run(["rebase", "--abort"])
            if push.returncode != 0:
                return False, (push.stderr or push.stdout or "git push ناموفق بود؛ ممکن است مجوز نوشتن یا Branch protection مانع شده باشد.")[-700:]
        return True, "در مخزن GitHub ثبت شد."
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.exception("Current repository commit failed")
        return False, str(exc)[:500]


def save_bot_config(config: dict[str, Any]) -> tuple[bool, str]:
    with _STORAGE_LOCK:
        _atomic_json(BOT_CONFIG_PATH, config)
        return commit_current_repo(["data/bot_config.json"], "به‌روزرسانی تنظیمات ربات و کانال‌های یوتیوب")


def _next_number(records: list[dict[str, Any]]) -> int:
    nums = [int(item.get("number", 0)) for item in records if str(item.get("number", "")).isdigit()]
    return max(nums, default=0) + 1


def append_main_download(
    source_file: str | Path,
    *,
    title: str,
    url: str,
    requester_username: str,
    requester_name: str,
    quality: str,
    media_type: str = "video",
    description: str = "",
) -> tuple[Path, dict[str, Any], bool, str]:
    """Copy a downloaded file into downloads/, append data.json, and push both."""
    source = Path(source_file)
    if not source.is_file():
        raise FileNotFoundError("فایل دانلودشده پیدا نشد.")
    if source.stat().st_size > MAX_GITHUB_FILE_BYTES:
        raise ValueError("حجم فایل از سقف امن ۹۵ مگابایت برای ثبت مستقیم در GitHub بیشتر است.")
    extension = source.suffix.lower() or (".mp3" if media_type == "audio" else ".mp4")
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension):
        extension = ".mp4" if media_type == "video" else ".mp3"

    with _STORAGE_LOCK:
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        index = _read_json(DOWNLOAD_INDEX, {"version": 1, "downloads": []})
        records = index.get("downloads") if isinstance(index.get("downloads"), list) else []
        number = _next_number(records)
        filename = f"{BOT_FILE_PREFIX}-{number}{extension}"
        destination = DOWNLOAD_DIR / filename
        shutil.copy2(source, destination)
        now = _now()
        username = "TLP" if requester_username == "TLP" else requester_username.lstrip("@")
        record = {
            "number": number,
            "file": filename,
            "title": title or filename,
            "date": now.isoformat(timespec="seconds"),
            "youtube_url": url,
            "requester": {
                "username": username,
                "name": requester_name,
            },
            "quality": quality,
            "type": media_type,
            "description": (description or "")[:3000],
        }
        records.append(record)
        index["version"] = 1
        index["downloads"] = records
        _atomic_json(DOWNLOAD_INDEX, index)
        ok, detail = commit_current_repo(
            [f"downloads/{filename}", "downloads/data.json"],
            f"ذخیره دانلود یوتیوب: {filename}",
        )
        return destination, record, ok, detail


def _all_file_auth_env(token: str) -> dict[str, str]:
    env = os.environ.copy()
    env["ALL_FILE_TOKEN"] = token
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def archive_channel_video(
    source_file: str | Path,
    *,
    repository: str,
    token: str,
    slug: str,
    channel_handle: str,
    channel_title: str,
    video_id: str,
    title: str,
    url: str,
    upload_date: str,
    description: str = "",
) -> tuple[str, str]:
    """Clone All-file, save video under storage/youtuber/<slug>/, update data.json."""
    source = Path(source_file)
    if not token:
        raise RuntimeError("Secret با نام ALL_FILE_TOKEN تنظیم نشده است.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise ValueError("Secret با نام ALL_FILE_REPO باید به شکل owner/All-file باشد.")
    if not re.fullmatch(r"[a-z0-9_-]{1,48}", slug or ""):
        raise ValueError("نام پوشه کانال معتبر نیست؛ فقط حروف انگلیسی کوچک، عدد، خط تیره و زیرخط مجاز است.")
    if source.stat().st_size > MAX_GITHUB_FILE_BYTES:
        raise ValueError("حجم ویدیو از سقف ۹۵ مگابایت GitHub بیشتر است.")

    with _STORAGE_LOCK, tempfile.TemporaryDirectory(prefix="all-file-") as temp_dir:
        temp_root = Path(temp_dir)
        repo_dir = temp_root / "repo"
        askpass = temp_root / "git-askpass.sh"
        askpass.write_text(
            '#!/bin/sh\ncase "$1" in\n  *Username*) echo "x-access-token" ;;\n  *Password*) echo "$ALL_FILE_TOKEN" ;;\n  *) echo "" ;;\nesac\n',
            encoding="utf-8",
        )
        askpass.chmod(0o700)
        env = _all_file_auth_env(token)
        env["GIT_ASKPASS"] = str(askpass)
        clone = subprocess.run(
            ["git", "clone", "--depth", "1", f"https://github.com/{repository}.git", str(repo_dir)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=240,
        )
        if clone.returncode != 0:
            raise RuntimeError("دسترسی به مخزن All-file ناموفق بود. نام مخزن و مجوز Contents: Read and write توکن را بررسی کن. " + (clone.stderr or "")[-400:])

        relative_dir = Path("storage") / "youtuber" / slug
        target_dir = repo_dir / relative_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        index_path = target_dir / "data.json"
        index = _read_json(index_path, {"version": 1, "channel": {"handle": channel_handle, "title": channel_title, "slug": slug}, "videos": []})
        videos = index.get("videos") if isinstance(index.get("videos"), list) else []
        existing = next((item for item in videos if item.get("youtube_video_id") == video_id), None)
        if existing:
            return existing.get("file", ""), "این ویدیو قبلاً در All-file ذخیره شده بود."

        number = _next_number(videos)
        extension = source.suffix.lower() or ".mp4"
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension):
            extension = ".mp4"
        filename = f"{BOT_FILE_PREFIX}-{number}{extension}"
        shutil.copy2(source, target_dir / filename)
        now = _now()
        normalized_upload_date = upload_date
        if isinstance(upload_date, str) and re.fullmatch(r"\d{8}", upload_date):
            normalized_upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
        videos.append({
            "number": number,
            "file": filename,
            "title": title or filename,
            "youtube_video_id": video_id,
            "youtube_url": url,
            "upload_date": normalized_upload_date,
            "downloaded_at": now.isoformat(timespec="seconds"),
            "channel_handle": channel_handle,
            "channel_title": channel_title,
            "description": (description or "")[:3000],
        })
        index["version"] = 1
        index["channel"] = {"handle": channel_handle, "title": channel_title, "slug": slug}
        index["videos"] = videos
        _atomic_json(index_path, index)

        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=repo_dir, check=True, env=env)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=repo_dir, check=True, env=env)
        add = subprocess.run(["git", "add", "--", str(relative_dir)], cwd=repo_dir, text=True, capture_output=True, env=env)
        if add.returncode != 0:
            raise RuntimeError("ثبت فایل‌ها در Git مخزن All-file ناموفق بود: " + (add.stderr or "")[-400:])
        commit = subprocess.run(["git", "commit", "-m", f"آرشیو ویدیوی {channel_handle}: {filename}"], cwd=repo_dir, text=True, capture_output=True, env=env)
        if commit.returncode != 0:
            raise RuntimeError("Commit در مخزن All-file ناموفق بود: " + (commit.stderr or "")[-400:])
        push = subprocess.run(["git", "push", "origin", "HEAD"], cwd=repo_dir, text=True, capture_output=True, env=env, timeout=240)
        if push.returncode != 0:
            raise RuntimeError("ارسال فایل به مخزن All-file ناموفق بود: " + (push.stderr or "")[-500:])
        return str(relative_dir / filename), "ویدیو در مخزن All-file ذخیره شد."
