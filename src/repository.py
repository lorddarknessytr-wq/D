"""Git-backed download indexes and YouTube channel configuration."""
from __future__ import annotations

import json
import hashlib
import hmac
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
STATE_DIR = ROOT / "state"
STATE_PATHS = {
    "telegram": STATE_DIR / "telegram_state.json",
    "rubika": STATE_DIR / "rubika_state.json",
}


def _default_platform_state(platform: str) -> dict[str, Any]:
    owner = "TheLord_Darkness" if platform == "telegram" else "Lord_Phantom"
    return {
        "version": 1,
        "platform": platform,
        "updated_at": None,
        "owner_username": owner,
        "stats": {
            "users": 0,
            "messages": 0,
            "downloads": 0,
            "video_downloads": 0,
            "audio_downloads": 0,
            "membership_checks": 0,
        },
        # User keys are HMAC digests, never raw Telegram/Rubika IDs.
        "users": {},
        "membership_cache": {},
        "settings": {
            "forced_join_channel": None,
            "forced_join_channels": {},
            "forced_join_links": {},
            "youtube_channels": [],
        },
        "cache": {"youtube": {}},
        "recent_downloads": [],
    }


def _platform_path(platform: str) -> Path:
    if platform not in STATE_PATHS:
        raise ValueError("پلتفرم وضعیت باید telegram یا rubika باشد.")
    return STATE_PATHS[platform]


def _state_user_key(platform: str, user_id: Any) -> str:
    secret_name = "TOKEN" if platform == "telegram" else "RUBIKA_TOKEN"
    secret = os.getenv(secret_name, "") or os.getenv("STATE_HASH_SALT", "TLP-state")
    return hmac.new(secret.encode("utf-8"), str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def load_platform_state(platform: str) -> dict[str, Any]:
    """Load one platform's state JSON with safe defaults and schema migration."""
    path = _platform_path(platform)
    with _STORAGE_LOCK:
        state = _read_json(path, _default_platform_state(platform))
        defaults = _default_platform_state(platform)
        for key, value in defaults.items():
            if key not in state or not isinstance(state.get(key), type(value)):
                state[key] = value
        if not isinstance(state.get("stats"), dict):
            state["stats"] = defaults["stats"].copy()
        for key, value in defaults["stats"].items():
            try:
                state["stats"][key] = max(0, int(state["stats"].get(key, value)))
            except (TypeError, ValueError):
                state["stats"][key] = value
        if not isinstance(state.get("settings"), dict):
            state["settings"] = defaults["settings"].copy()
        for key, value in defaults["settings"].items():
            state["settings"].setdefault(key, value)
        for key, fallback in (("users", {}), ("membership_cache", {}), ("recent_downloads", [])):
            if not isinstance(state.get(key), type(fallback)):
                state[key] = fallback.copy()
        if not isinstance(state.get("cache"), dict):
            state["cache"] = {"youtube": {}}
        if not isinstance(state["cache"].get("youtube"), dict):
            state["cache"]["youtube"] = {}
        return state


def save_platform_state(platform: str, state: dict[str, Any]) -> None:
    """Atomically save state locally; GitHub persistence is batched by main.py."""
    path = _platform_path(platform)
    with _STORAGE_LOCK:
        state["version"] = 1
        state["platform"] = platform
        state["updated_at"] = _now().isoformat(timespec="seconds")
        _atomic_json(path, state)


def update_platform_state(platform: str, updater) -> dict[str, Any]:
    with _STORAGE_LOCK:
        state = load_platform_state(platform)
        updater(state)
        save_platform_state(platform, state)
        return state


def record_platform_user(platform: str, user_id: Any) -> None:
    if user_id is None or str(user_id).strip() == "":
        return
    digest = _state_user_key(platform, user_id)
    now = _now().isoformat(timespec="seconds")
    def apply(state: dict[str, Any]) -> None:
        users = state.setdefault("users", {})
        user = users.setdefault(digest, {"first_seen": now, "messages": 0})
        user["last_seen"] = now
        user["messages"] = int(user.get("messages", 0)) + 1
        stats = state.setdefault("stats", {})
        stats["users"] = len(users)
        stats["messages"] = int(stats.get("messages", 0)) + 1
    update_platform_state(platform, apply)


def record_platform_membership(platform: str, user_id: Any, joined: bool, channel: str | None = None) -> None:
    if user_id is None:
        return
    digest = _state_user_key(platform, user_id)
    now = _now().isoformat(timespec="seconds")
    def apply(state: dict[str, Any]) -> None:
        cache = state.setdefault("membership_cache", {})
        cache[digest] = {"joined": bool(joined), "channel": channel, "checked_at": now}
        # Bound state growth while retaining the most recent checks.
        while len(cache) > 2000:
            cache.pop(next(iter(cache)))
        stats = state.setdefault("stats", {})
        stats["membership_checks"] = int(stats.get("membership_checks", 0)) + 1
    update_platform_state(platform, apply)


def cache_platform_video(platform: str, url: str, info: dict[str, Any], qualities: dict[int, str]) -> None:
    key = hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:32]
    item = {
        "video_id": str(info.get("id") or ""),
        "title": str(info.get("title") or "")[:300],
        "thumbnail": str(info.get("thumbnail") or "")[:1000],
        "qualities": {str(k): str(v) for k, v in qualities.items()},
        "cached_at": _now().isoformat(timespec="seconds"),
    }
    def apply(state: dict[str, Any]) -> None:
        cache = state.setdefault("cache", {}).setdefault("youtube", {})
        cache[key] = item
        while len(cache) > 50:
            cache.pop(next(iter(cache)))
    update_platform_state(platform, apply)


def record_platform_download(platform: str, media_type: str, file_name: str, title: str, quality: str) -> None:
    now = _now().isoformat(timespec="seconds")
    def apply(state: dict[str, Any]) -> None:
        stats = state.setdefault("stats", {})
        stats["downloads"] = int(stats.get("downloads", 0)) + 1
        key = "audio_downloads" if media_type == "audio" else "video_downloads"
        stats[key] = int(stats.get(key, 0)) + 1
        recent = state.setdefault("recent_downloads", [])
        recent.append({"file": file_name, "title": (title or "")[:300], "quality": quality, "type": media_type, "date": now})
        del recent[:-30]
    update_platform_state(platform, apply)


def flush_platform_states() -> tuple[bool, str]:
    """Persist both JSON state files as one small commit; no user IDs are exposed."""
    with _STORAGE_LOCK:
        for path in STATE_PATHS.values():
            if not path.exists():
                _atomic_json(path, _default_platform_state(path.stem.replace("_state", "")))
        return commit_current_repo(
            ["state/telegram_state.json", "state/rubika_state.json"],
            "ذخیره وضعیت ربات‌های تلگرام و روبیکا",
        )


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
    default = {"version": 1, "forced_join_channel": None, "forced_join_channels": {}, "forced_join_links": {}, "channels": []}
    with _STORAGE_LOCK:
        config = _read_json(BOT_CONFIG_PATH, default)
        config.setdefault("version", 1)
        config.setdefault("forced_join_channel", None)
        config.setdefault("forced_join_channels", {})
        config.setdefault("forced_join_links", {})
        if not isinstance(config["forced_join_channels"], dict):
            config["forced_join_channels"] = {}
        if not isinstance(config["forced_join_links"], dict):
            config["forced_join_links"] = {}
        # Migrate the former shared Telegram-only field without losing its value.
        if config.get("forced_join_channel") and not config["forced_join_channels"].get("telegram"):
            config["forced_join_channels"]["telegram"] = config["forced_join_channel"]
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
    """Serialize every commit/push from Telegram, Rubika and the watcher."""
    with _STORAGE_LOCK:
        return _commit_current_repo_locked(paths, message)


def _commit_current_repo_locked(paths: list[str], message: str) -> tuple[bool, str]:
    """Commit and push selected paths; caller holds the shared repository lock."""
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
            # -X theirs while rebasing = our (local) version wins on conflicting hunks (state files).
            rebase = _git_run(["rebase", "-X", "theirs", f"origin/{branch}"])
            if rebase.returncode == 0:
                push = _git_run(["push", "origin", branch])
            else:
                _git_run(["rebase", "--abort"])
                # Last resort: drop the pile of local commits, keep the working tree, and
                # re-commit ONLY the requested paths on top of the remote branch.
                _git_run(["reset", "--mixed", f"origin/{branch}"])
                _git_run(["add", "--", *paths])
                if _git_run(["diff", "--cached", "--quiet"]).returncode != 0:
                    _git_run(["commit", "-m", message])
                push = _git_run(["push", "origin", branch])
            if push.returncode != 0:
                return False, (push.stderr or push.stdout or "git push ناموفق بود؛ ممکن است مجوز نوشتن یا Branch protection مانع شده باشد.")[-700:]
        return True, "در مخزن GitHub ثبت شد."
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.exception("Current repository commit failed")
        return False, str(exc)[:500]


def save_bot_config(config: dict[str, Any]) -> tuple[bool, str]:
    """Persist one shared config and mirror the same channel settings to both platform states."""
    with _STORAGE_LOCK:
        _atomic_json(BOT_CONFIG_PATH, config)
        forced_join_channels = config.get("forced_join_channels") or {}
        forced_join_links = config.get("forced_join_links") or {}
        shared_channels = [
            {"slug": item.get("slug"), "handle": item.get("handle"), "last_video_id": item.get("last_video_id")}
            for item in (config.get("channels") or []) if isinstance(item, dict)
        ]
        for platform in ("telegram", "rubika"):
            state = load_platform_state(platform)
            settings = state.setdefault("settings", {})
            settings["forced_join_channel"] = forced_join_channels.get(platform) or (config.get("forced_join_channel") if platform == "telegram" else None)
            settings["forced_join_channels"] = dict(forced_join_channels)
            settings["forced_join_links"] = dict(forced_join_links)
            settings["youtube_channels"] = shared_channels
            save_platform_state(platform, state)
        return commit_current_repo(["data/bot_config.json", "state/telegram_state.json", "state/rubika_state.json"], "به‌روزرسانی تنظیمات مشترک دو ربات")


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
    platform: str = "telegram",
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
            "platform": platform if platform in {"telegram", "rubika", "manual"} else "telegram",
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
        record_platform_download(platform if platform in {"telegram", "rubika"} else "telegram", media_type, filename, title, quality)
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
    if not source.is_file():
        raise FileNotFoundError("فایل ویدیویی برای آرشیو پیدا نشد.")
    if source.stat().st_size <= 0:
        raise ValueError("فایل ویدیویی خالی است.")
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



def test_all_file_connection(
    repository: str | None = None,
    token: str | None = None,
) -> tuple[bool, str]:
    """Clone All-file, create/update a test file, push it, and verify remote HEAD."""
    import datetime as _datetime

    repository = (repository or os.getenv("ALL_FILE_REPO") or "").strip()
    token = (token or os.getenv("ALL_FILE_TOKEN") or "").strip()
    if not token:
        return False, "Secret با نام ALL_FILE_TOKEN تنظیم نشده است."
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        return False, "Secret با نام ALL_FILE_REPO باید به شکل owner/All-file باشد."

    with _STORAGE_LOCK, tempfile.TemporaryDirectory(prefix="all-file-connection-test-") as temp_dir:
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
        env["GIT_TERMINAL_PROMPT"] = "0"

        def run(args: list[str], *, cwd: Path | None = None, timeout: int = 180):
            return subprocess.run(
                ["git", *args], cwd=str(cwd or repo_dir), env=env,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
            )

        def safe_detail(result: subprocess.CompletedProcess[str]) -> str:
            detail = (result.stderr or result.stdout or "خطای نامشخص").strip()
            if token:
                detail = detail.replace(token, "[REDACTED]")
            return detail[-700:]

        try:
            clone = run(["clone", "--depth", "1", f"https://github.com/{repository}.git", str(repo_dir)], cwd=temp_root, timeout=240)
            if clone.returncode != 0:
                return False, "اتصال/خواندن مخزن All-file ناموفق بود: " + safe_detail(clone)

            branch_result = run(["branch", "--show-current"])
            branch = (branch_result.stdout or "").strip()
            if branch_result.returncode != 0 or not branch:
                return False, "شاخه پیش‌فرض مخزن All-file شناسایی نشد. مخزن باید حداقل یک Commit داشته باشد."

            test_relative = Path("storage") / "TLP-connection-test.txt"
            test_path = repo_dir / test_relative
            test_path.parent.mkdir(parents=True, exist_ok=True)
            now = _datetime.datetime.now(_datetime.timezone.utc).isoformat(timespec="seconds")
            test_path.write_text(
                "TLP Downloader Bot - All-file connection test\n"
                f"Status: write access confirmed\nUTC: {now}\nRepository: {repository}\n",
                encoding="utf-8",
            )

            for key, value in (("user.name", "TLP Downloader Bot"), ("user.email", "41898282+github-actions[bot]@users.noreply.github.com")):
                configured = run(["config", key, value])
                if configured.returncode != 0:
                    return False, "تنظیم Git ناموفق بود: " + safe_detail(configured)

            add = run(["add", "-f", "--", str(test_relative)])
            if add.returncode != 0:
                return False, "ساخت فایل انجام شد اما git add ناموفق بود: " + safe_detail(add)
            commit = run(["commit", "-m", "TLP bot: verify All-file repository access"])
            if commit.returncode != 0:
                return False, "فایل تست ساخته شد اما Commit ناموفق بود: " + safe_detail(commit)

            local_head = run(["rev-parse", "HEAD"])
            if local_head.returncode != 0:
                return False, "Commit ساخته شد اما شناسه آن خوانده نشد: " + safe_detail(local_head)
            push = run(["push", "origin", f"HEAD:refs/heads/{branch}"], timeout=240)
            if push.returncode != 0:
                return False, "خواندن مخزن موفق بود، اما دسترسی نوشتن/Push ناموفق است: " + safe_detail(push)

            remote = run(["ls-remote", "origin", f"refs/heads/{branch}"], timeout=120)
            if remote.returncode != 0:
                return False, "Push انجام شد اما تأیید Commit از مخزن راه‌دور ناموفق بود: " + safe_detail(remote)
            remote_head = (remote.stdout or "").split()[0] if (remote.stdout or "").split() else ""
            if remote_head != local_head.stdout.strip():
                return False, "Push اجرا شد اما Commit راه‌دور با Commit آزمایشی یکسان نیست."

            file_url = f"https://github.com/{repository}/blob/{branch}/{test_relative.as_posix()}"
            return True, (
                "✅ اتصال خواندن و نوشتن به مخزن All-file موفق است.\n"
                f"شاخه: {branch}\n"
                f"فایل آزمایشی ساخته و Push شد: {test_relative.as_posix()}\n"
                f"لینک فایل: {file_url}"
            )
        except subprocess.TimeoutExpired:
            return False, "آزمایش اتصال به علت پایان زمان مجاز Git متوقف شد."
        except OSError as exc:
            message = str(exc).replace(token, "[REDACTED]") if token else str(exc)
            return False, "اجرای آزمایش مخزن ناموفق بود: " + message[:500]
