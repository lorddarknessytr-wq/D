from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELF = Path(__file__).resolve()
BOOTSTRAP_WORKFLOW = ROOT / ".github/workflows/remove-rubika-telegram-only.yml"
TOKENS = ("rubika", "maxrubika", "openmoderate", "روبیکا", "RUBIKA_")


def read_text(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"فایل ضروری پیدا نشد: {path.relative_to(ROOT)}")
    return path.read_text(encoding="utf-8")


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8", newline="\n")


def replace_top_level_function(source: str, name: str, replacement: str) -> str:
    pattern = re.compile(
        rf"(?ms)^(?:async\s+)?def {re.escape(name)}\s*\(.*?(?=^(?:async\s+)?def |\Z)"
    )
    matches = list(pattern.finditer(source))
    if len(matches) != 1:
        raise RuntimeError(f"تابع {name} باید دقیقاً یک‌بار باشد؛ تعداد فعلی: {len(matches)}")
    match = matches[0]
    return source[:match.start()] + replacement.rstrip() + "\n\n" + source[match.end():].lstrip("\n")


def remove_top_level_function(source: str, name: str) -> str:
    return replace_top_level_function(source, name, "")


def edit_main() -> None:
    path = ROOT / "main.py"
    text = read_text(path)
    text = re.sub(r"(?m)^from src\.rubika import start_rubika_bot\s*\n", "", text)

    # Current repository layout: the second-platform startup block is explicitly
    # bracketed by the MAXRubika comment and the final assignment in the except.
    text, count = re.subn(
        r"(?ms)^    # MAXRubika.*?^        rubika_thread = None\s*\n",
        "",
        text,
        count=1,
    )
    if count == 0:
        # Accept the earlier v3.3 layout where the comment text may differ.
        text, count = re.subn(
            r"(?ms)^    try:\n        rubika_thread = start_rubika_bot\(\).*?^        rubika_thread = None\s*\n",
            "",
            text,
            count=1,
        )
    if "start_rubika_bot" in text or re.search(r"rubika|روبیکا", text, re.I):
        raise RuntimeError("بلوک راه‌اندازی دوم در main.py کامل شناسایی نشد؛ هیچ حذف حدسی انجام نشد.")
    text = text.replace('name="platform-state-flusher"', 'name="telegram-state-flusher"')
    text = text.replace('name="state-flusher"', 'name="telegram-state-flusher"')
    write_text(path, text)


def edit_requirements() -> None:
    path = ROOT / "requirements.txt"
    lines = read_text(path).splitlines()
    kept = [line for line in lines if not re.search(r"maxrubika|openmoderate", line, re.I)]
    if len(kept) == len(lines):
        raise RuntimeError("وابستگی پلتفرم دوم در requirements.txt پیدا نشد؛ فایل با ساختار مورد انتظار فرق دارد.")
    write_text(path, "\n".join(kept).rstrip() + "\n")


def remove_workflow_steps(source: str) -> str:
    lines = source.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if re.match(r"^      - ", line)]
    if not starts:
        raise RuntimeError("هیچ مرحله‌ای در Workflow تلگرام پیدا نشد.")
    remove: set[int] = set()
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        block = "".join(lines[start:end]).casefold()
        if any(token.casefold() in block for token in TOKENS):
            remove.update(range(start, end))
    return "".join(line for i, line in enumerate(lines) if i not in remove)


def edit_telegram_workflow() -> None:
    path = ROOT / ".github/workflows/telegram-bot.yml"
    text = read_text(path)
    original = text

    text = text.replace("Run Telegram and Rubika bots", "Run Telegram bot only")
    text = text.replace("Run Telegram and Rubika", "Run Telegram")
    text = text.replace("اجرای هم‌زمان ربات تلگرام، روبیکا و پایش کانال‌ها", "اجرای ربات تلگرام و پایش کانال‌ها")
    text = text.replace("اجرای ربات‌ها و پایش کانال‌ها با Python داخل library", "اجرای ربات تلگرام و پایش کانال‌ها با Python داخل library")
    text = text.replace("ربات‌های تلگرام و روبیکا", "ربات تلگرام")
    text = text.replace("دو ربات", "ربات تلگرام")
    text = re.sub(
        r"(?m)^[ \t]*if \[ -z \"\$\{RUBIKA_TOKEN:-\}\" \]; then echo .*?; else echo .*?; fi[ \t]*$",
        "          echo 'فقط ربات تلگرام فعال است.'",
        text,
    )

    # A fresh cache prefix prevents restoring the old venv with MAXRubika/Torch.
    text = text.replace(
        "tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-${{ env.BOT_MODE }}-${{ hashFiles('requirements-rubika.txt') }}-",
        "tlp-v37-python-telegram-${{ runner.os }}-ubuntu24-py312.16-${{ hashFiles('requirements.txt') }}-",
    )
    text = text.replace(
        "tlp-v33-python-bot-${{ runner.os }}-ubuntu24-py312.16-base-",
        "tlp-v37-python-telegram-${{ runner.os }}-ubuntu24-py312.16-",
    )
    text = text.replace("tlp-v33-python-bot", "tlp-v37-python-telegram")
    text = text.replace("${{ env.BOT_MODE }}-", "")
    text = text.replace("${{ hashFiles('requirements-rubika.txt') }}", "${{ hashFiles('requirements.txt') }}")

    # Strip optional integration env vars without affecting YAML indentation.
    text = re.sub(
        r"(?m)^[ \t]*(?:RUBIKA_[A-Z0-9_]+|BOT_MODE|OPENMODERATE_[A-Z0-9_]+|TORCH_HOME|HF_HOME):.*\n",
        "",
        text,
    )
    text = text.replace(
        "mkdir -p library/bin library/pip-cache library/deno-cache library/openmoderate library/torch library/huggingface library/cache",
        "mkdir -p library/bin library/pip-cache library/deno-cache library/cache",
    )
    text = text.replace(", maxrubika", "")
    text = text.replace("maxrubika, ", "")
    text = re.sub(r"(?m)^[ \t]*assert m\.version\(['\"]maxrubika['\"]\).*\n", "", text)
    text = re.sub(r"(?m)^[ \t]*#.*(?:Rubika|روبیکا|OpenModerate|MAXRubika).*\n", "", text, flags=re.I)
    text = remove_workflow_steps(text)
    text = re.sub(r"(?m)^[ \t]*#.*(?:Rubika|روبیکا|OpenModerate|MAXRubika).*\n", "", text, flags=re.I)
    text = re.sub(r"(?m)^.*requirements-rubika\.txt.*\n", "", text)

    if text == original:
        raise RuntimeError("هیچ تغییری در Workflow تلگرام اعمال نشد.")
    if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_|BOT_MODE", text, re.I):
        leftovers = [line.strip() for line in text.splitlines() if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_|BOT_MODE", line, re.I)]
        raise RuntimeError("ارجاع باقیمانده در Workflow تلگرام: " + " | ".join(leftovers[:8]))
    write_text(path, text)


def edit_repository() -> None:
    path = ROOT / "src/repository.py"
    text = read_text(path)

    text, count = re.subn(
        r'(?ms)^STATE_PATHS = \{\n.*?^\}\n',
        'STATE_PATHS = {"telegram": STATE_DIR / "telegram_state.json"}\n',
        text,
        count=1,
    )
    if count != 1:
        raise RuntimeError("تعریف STATE_PATHS در repository.py مطابق انتظار نیست.")

    text = text.replace('owner = "TheLord_Darkness" if platform == "telegram" else "Lord_Phantom"', 'owner = "TheLord_Darkness"')
    text = text.replace('"platform": platform,', '"platform": "telegram",', 1)
    text = text.replace("# User keys are HMAC digests, never raw Telegram/Rubika IDs.", "# User keys are HMAC digests; raw Telegram IDs are never stored.")
    text = text.replace("platform باید telegram یا rubika باشد", "فقط وضعیت تلگرام پشتیبانی می‌شود")
    text = text.replace('"""Serialize every commit/push from Telegram, Rubika and the watcher."""', '"""Serialize commits and pushes from Telegram and the channel watcher."""')
    text = text.replace('"""Persist both JSON state files as one small commit; no user IDs are exposed."""', '"""Persist the Telegram JSON state file as one small commit; no user IDs are exposed."""')
    text = text.replace('"ذخیره وضعیت ربات‌های تلگرام و روبیکا"', '"ذخیره وضعیت ربات تلگرام"')
    text = text.replace('"به‌روزرسانی تنظیمات مشترک دو ربات"', '"به‌روزرسانی تنظیمات ربات تلگرام"')

    text = replace_top_level_function(
        text,
        "_platform_path",
        '''def _platform_path(platform: str) -> Path:
    if platform != "telegram":
        raise ValueError("تنها وضعیت تلگرام پشتیبانی می‌شود.")
    return STATE_PATHS["telegram"]''',
    )
    text = replace_top_level_function(
        text,
        "_state_user_key",
        '''def _state_user_key(platform: str, user_id: Any) -> str:
    secret = os.getenv("TOKEN", "") or os.getenv("STATE_HASH_SALT", "TLP-state")
    return hmac.new(secret.encode("utf-8"), str(user_id).encode("utf-8"), hashlib.sha256).hexdigest()[:32]''',
    )
    text = replace_top_level_function(
        text,
        "flush_platform_states",
        '''def flush_platform_states() -> tuple[bool, str]:
    """Persist the Telegram state file as one small commit."""
    with _STORAGE_LOCK:
        path = STATE_PATHS["telegram"]
        if not path.exists():
            _atomic_json(path, _default_platform_state("telegram"))
        return commit_current_repo(
            ["state/telegram_state.json"],
            "ذخیره وضعیت ربات تلگرام",
        )''',
    )
    text = replace_top_level_function(
        text,
        "load_bot_config",
        '''def load_bot_config() -> dict[str, Any]:
    default = {"version": 1, "forced_join_channel": None, "forced_join_channels": {}, "forced_join_links": {}, "channels": []}
    with _STORAGE_LOCK:
        config = _read_json(BOT_CONFIG_PATH, default)
        config.setdefault("version", 1)
        config.setdefault("forced_join_channel", None)
        raw_channels = config.get("forced_join_channels")
        raw_links = config.get("forced_join_links")
        raw_channels = raw_channels if isinstance(raw_channels, dict) else {}
        raw_links = raw_links if isinstance(raw_links, dict) else {}
        channel = raw_channels.get("telegram") or config.get("forced_join_channel")
        link = raw_links.get("telegram")
        config["forced_join_channels"] = {"telegram": channel} if channel else {}
        config["forced_join_links"] = {"telegram": link} if link else {}
        config.setdefault("channels", [])
        if not isinstance(config["channels"], list):
            config["channels"] = []
        return config''',
    )
    text = replace_top_level_function(
        text,
        "save_bot_config",
        '''def save_bot_config(config: dict[str, Any]) -> tuple[bool, str]:
    """Persist Telegram join settings and YouTube channel configuration."""
    with _STORAGE_LOCK:
        current = dict(config or {})
        raw_channels = current.get("forced_join_channels")
        raw_links = current.get("forced_join_links")
        raw_channels = raw_channels if isinstance(raw_channels, dict) else {}
        raw_links = raw_links if isinstance(raw_links, dict) else {}
        channel = raw_channels.get("telegram") or current.get("forced_join_channel")
        link = raw_links.get("telegram")
        current["forced_join_channel"] = channel
        current["forced_join_channels"] = {"telegram": channel} if channel else {}
        current["forced_join_links"] = {"telegram": link} if link else {}
        _atomic_json(BOT_CONFIG_PATH, current)

        state = load_platform_state("telegram")
        settings = state.setdefault("settings", {})
        settings["forced_join_channel"] = channel
        settings["forced_join_channels"] = current["forced_join_channels"]
        settings["forced_join_links"] = current["forced_join_links"]
        settings["youtube_channels"] = [
            {"slug": item.get("slug"), "handle": item.get("handle"), "last_video_id": item.get("last_video_id")}
            for item in (current.get("channels") or []) if isinstance(item, dict)
        ]
        save_platform_state("telegram", state)
        return commit_current_repo(
            ["data/bot_config.json", "state/telegram_state.json"],
            "به‌روزرسانی تنظیمات ربات تلگرام",
        )''',
    )

    # Remove legacy multi-platform keys from the loaded Telegram state while
    # keeping every Telegram user, counter, cache and recent-download record.
    marker = '        if not isinstance(state["cache"].get("youtube"), dict):\n            state["cache"]["youtube"] = {}\n        return state'
    replacement = '''        if not isinstance(state["cache"].get("youtube"), dict):
            state["cache"]["youtube"] = {}
        state["platform"] = "telegram"
        settings = state.setdefault("settings", {})
        for setting_name in ("forced_join_channels", "forced_join_links"):
            value = settings.get(setting_name)
            value = value if isinstance(value, dict) else {}
            settings[setting_name] = ({"telegram": value["telegram"]} if value.get("telegram") else {})
        return state'''
    if marker not in text:
        raise RuntimeError("محل مهاجرت settings در load_platform_state پیدا نشد.")
    text = text.replace(marker, replacement, 1)

    text = text.replace(
        '"platform": platform if platform in {"telegram", "rubika", "manual"} else "telegram",',
        '"platform": "manual" if platform == "manual" else "telegram",',
    )
    text = text.replace(
        'record_platform_download(platform if platform in {"telegram", "rubika"} else "telegram", media_type, filename, title, quality)',
        'record_platform_download("telegram", media_type, filename, title, quality)',
    )

    leftovers = [line.strip() for line in text.splitlines() if re.search(r"rubika|maxrubika|روبیکا|RUBIKA_", line, re.I)]
    if leftovers:
        raise RuntimeError("ارجاع باقی‌مانده در repository.py: " + " | ".join(leftovers[:8]))
    write_text(path, text)


def edit_youtube_channels() -> None:
    path = ROOT / "src/youtube_channels.py"
    text = read_text(path)
    text = re.sub(r"(?m)^from html import unescape as html_unescape\s*\n", "", text)
    text = re.sub(r"(?m)^import threading\s*\n", "", text)
    text = re.sub(r"(?m)^_CHECK_REQUESTED = threading\.Event\(\)\s*\n", "", text)
    text = remove_top_level_function(text, "request_channels_check")
    text = replace_top_level_function(
        text,
        "_notify_owner",
        '''async def _notify_owner(bot: Bot, text: str) -> None:
    """Send channel watcher notifications to the Telegram owner."""
    owner_chat_id = get_owner_chat_id()
    if not owner_chat_id:
        logger.warning("Telegram owner chat ID is unknown; owner should send /start in Telegram.")
        return
    try:
        await bot.send_message(owner_chat_id, text[:4000])
    except Exception:
        logger.exception("Could not notify Telegram owner about watched channel")''',
    )
    text = replace_top_level_function(
        text,
        "watcher_loop",
        '''async def watcher_loop(bot: Bot) -> None:
    """Run the single Telegram YouTube-channel watcher."""
    while True:
        await poll_channels_once(bot)
        await asyncio.sleep(max(POLL_SECONDS, 120))''',
    )
    text = re.sub(r"(?m)^[ \t]*#.*(?:Rubika|روبیکا|MAXRubika).*\n", "", text, flags=re.I)
    if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_", text, re.I):
        leftovers = [line.strip() for line in text.splitlines() if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_", line, re.I)]
        raise RuntimeError("ارجاع باقی‌مانده در youtube_channels.py: " + " | ".join(leftovers[:8]))
    write_text(path, text)


def edit_downloader_comments() -> None:
    path = ROOT / "src/downloader.py"
    text = read_text(path)
    text = text.replace(
        "# Both Telegram and Rubika import this module in the same process. A single\n# process-wide gate therefore throttles requests from both bots together.",
        "# The Telegram bot and channel watcher share one process-wide request gate.",
    )
    text = text.replace(
        "Extend the shared pause used by Telegram, Rubika and the channel watcher.",
        "Extend the shared pause used by the Telegram bot and channel watcher.",
    )
    text = text.replace("Telegram, Rubika and common Android video players", "Telegram and common Android video players")
    text = re.sub(r"(?m)^[ \t]*#.*(?:Rubika|روبیکا|MAXRubika).*\n", "", text, flags=re.I)
    if re.search(r"rubika|maxrubika|روبیکا|RUBIKA_", text, re.I):
        raise RuntimeError("ارجاع باقی‌مانده در downloader.py؛ فایل عمداً دست‌نخورده نگه داشته شد.")
    write_text(path, text)


def sanitize_json_config() -> None:
    config_path = ROOT / "data/bot_config.json"
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
        for key in ("forced_join_channels", "forced_join_links"):
            value = config.get(key)
            value = value if isinstance(value, dict) else {}
            config[key] = ({"telegram": value["telegram"]} if value.get("telegram") else {})
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    state_path = ROOT / "state/telegram_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
        for key in ("forced_join_channels", "forced_join_links"):
            value = settings.get(key)
            value = value if isinstance(value, dict) else {}
            settings[key] = ({"telegram": value["telegram"]} if value.get("telegram") else {})
        state["settings"] = settings
        state["platform"] = "telegram"
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cleanup_ignored_paths() -> None:
    path = ROOT / ".gitignore"
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        kept = [line for line in lines if not re.search(r"openmoderate|torch|huggingface", line, re.I)]
        write_text(path, "\n".join(kept).rstrip() + "\n")


def delete_retired_code_and_installers() -> None:
    # The former platform state is archived, not destroyed. It is no longer read
    # by the application and keeps any historical aggregate data recoverable.
    old_state = ROOT / "state/rubika_state.json"
    if old_state.exists():
        archive = ROOT / "state/retired_platform_state.json"
        if archive.exists():
            archive = ROOT / "state/retired_platform_state.previous.json"
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(old_state), str(archive))

    # Remove only model runtimes that were installed exclusively for the retired
    # integration. Keep generic Python, FFmpeg, Deno and yt-dlp caches untouched.
    for relative in ("library/openmoderate", "library/torch", "library/huggingface", ".cache/openmoderate", ".cache/torch"):
        path = ROOT / relative
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    for relative in (
        "src/rubika.py",
        "src/moderation.py",
        "requirements-rubika.txt",
    ):
        path = ROOT / relative
        if path.exists():
            path.unlink()

    # Remove one-off integration fixers/tests which would otherwise leave dead
    # imports, stale installation instructions or a misleading second workflow.
    for folder in (ROOT / "tools", ROOT / "tests"):
        if not folder.exists():
            continue
        for path in list(folder.rglob("*.py")):
            if path.resolve() in {SELF}:
                continue
            body = path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_", body, re.I):
                path.unlink()

    workflows = ROOT / ".github/workflows"
    if workflows.exists():
        for path in list(workflows.iterdir()):
            if not path.is_file() or path.name in {
                "telegram-bot.yml",
                "youtube-download.yml",
                BOOTSTRAP_WORKFLOW.name,
            }:
                continue
            body = path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_", body, re.I):
                path.unlink()

    # Delete obsolete patch notes if they only describe the retired integration.
    for path in ROOT.glob("PATCH*"):
        if path.is_file() and re.search(r"rubika|maxrubika|openmoderate|روبیکا", path.read_text(encoding="utf-8", errors="replace"), re.I):
            path.unlink()


def verify_clean_tree() -> list[str]:
    # Validate executable/runtime files only. README files may legitimately
    # retain historical migration notes; they are documentation, not imports,
    # dependencies, configuration or active workflows.
    candidates: list[Path] = [
        ROOT / "main.py",
        ROOT / "requirements.txt",
        ROOT / ".gitignore",
    ]
    for folder in (ROOT / "src", ROOT / "tests"):
        if folder.exists():
            candidates.extend(folder.rglob("*.py"))
    workflows = ROOT / ".github/workflows"
    if workflows.exists():
        candidates.extend(workflows.glob("*.yml"))
        candidates.extend(workflows.glob("*.yaml"))
    tools = ROOT / "tools"
    if tools.exists():
        candidates.extend(tools.rglob("*.py"))

    checked: list[str] = []
    problems: list[str] = []
    pattern = re.compile(r"rubika|maxrubika|openmoderate|روبیکا|RUBIKA_", re.I)
    for path in candidates:
        if not path.is_file():
            continue
        # The one-shot installer must contain the name of the integration it
        # removes, but it is deleted before the final commit.
        if path.resolve() == SELF or path.resolve() == BOOTSTRAP_WORKFLOW.resolve():
            continue
        body = path.read_text(encoding="utf-8", errors="replace")
        if pattern.search(body):
            problems.append(str(path.relative_to(ROOT)))
        checked.append(str(path.relative_to(ROOT)))

    if problems:
        raise RuntimeError("ارجاع‌های باقی‌مانده در کد/Workflow: " + ", ".join(problems))
    if (ROOT / "src/rubika.py").exists() or (ROOT / "src/moderation.py").exists():
        raise RuntimeError("فایل‌های پلتفرم دوم هنوز حذف نشده‌اند.")
    if (ROOT / "requirements-rubika.txt").exists():
        raise RuntimeError("requirements-rubika.txt هنوز وجود دارد.")
    return checked


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleanup-bootstrap", action="store_true")
    args = parser.parse_args()

    if args.cleanup_bootstrap:
        if BOOTSTRAP_WORKFLOW.exists():
            BOOTSTRAP_WORKFLOW.unlink()
        if SELF.exists():
            SELF.unlink()
        print("One-time Telegram-only installer files removed.")
        return

    required = (
        ROOT / "main.py",
        ROOT / "requirements.txt",
        ROOT / "src/repository.py",
        ROOT / "src/youtube_channels.py",
        ROOT / "src/downloader.py",
        ROOT / ".github/workflows/telegram-bot.yml",
    )
    for path in required:
        read_text(path)

    edit_main()
    edit_requirements()
    edit_repository()
    edit_youtube_channels()
    edit_downloader_comments()
    edit_telegram_workflow()
    sanitize_json_config()
    cleanup_ignored_paths()
    delete_retired_code_and_installers()
    checked = verify_clean_tree()

    print("TLP Telegram-only migration applied.")
    print(f"Checked {len(checked)} runtime/source/workflow files; no retired-platform code or dependencies remain.")
    print("Telegram users, counters, download history, YouTube channels, cookies, proxy settings and bot secrets were not cleared.")
    print("The retired platform state, if present, was moved to state/retired_platform_state.json as an inactive archive.")


if __name__ == "__main__":
    main()
