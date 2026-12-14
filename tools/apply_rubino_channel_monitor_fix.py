#!/usr/bin/env python3
"""Install TLP Rubino channel monitor v1.3.6 without touching GitHub workflows.

This installer intentionally never opens, edits, backs up, stages, or deletes
anything under .github/workflows.  The existing Actions App therefore only
needs contents:write permission.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.3.6"
HOOK = "    _install_channel_seed_cursor_fix(pipeline)\n"
RUNTIME_ENV_LINE = '    _tlp_monitor_os.environ["YOUTUBE_CHANNEL_POLL_SECONDS"] = "300"\n'
RUNTIME_IMPORT_LINE = "    from src.rubino_channel_monitor import install_channel_monitor\n"
RUNTIME_INSTALL_LINE = "    install_channel_monitor(pipeline)\n"


def _backup(path: Path) -> None:
    # Only Python source files are backed up. Never create a backup under
    # .github/workflows; that folder is intentionally outside this installer.
    target = path.with_name(path.name + f".pre_tlp_channel_monitor_v{VERSION}.bak")
    if not target.exists():
        shutil.copy2(path, target)


def _atomic_write(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _patch_runtime(source: str) -> tuple[str, bool]:
    if RUNTIME_INSTALL_LINE in source:
        # Previous v1.3.5 hook exists. Ensure its polling override is applied
        # before install_channel_monitor and before the watcher loop starts.
        if RUNTIME_ENV_LINE in source:
            return source, False
        if source.count(RUNTIME_INSTALL_LINE) != 1:
            raise RuntimeError("نقطهٔ نصب monitor در rubino_runtime.py یکتا نیست.")
        source = source.replace(
            RUNTIME_INSTALL_LINE,
            "    import os as _tlp_monitor_os\n" + RUNTIME_ENV_LINE + RUNTIME_INSTALL_LINE,
            1,
        )
        return source, True

    if source.count(HOOK) != 1:
        raise RuntimeError("محل اتصال runtime با نسخهٔ فعلی سازگار نیست؛ هیچ فایلی تغییر نکرد.")
    insertion = (
        HOOK
        + "    import os as _tlp_monitor_os\n"
        + RUNTIME_ENV_LINE
        + RUNTIME_IMPORT_LINE
        + RUNTIME_INSTALL_LINE
    )
    return source.replace(HOOK, insertion, 1), True


def _patch_archive_checkpoint(source: str) -> tuple[str, bool]:
    marker = "TLP_KEEP_ARCHIVE_BASELINE_V1_3_6"
    if marker in source or "TLP_KEEP_ARCHIVE_BASELINE_V1" in source:
        return source, False

    start_marker = "            if not found_baseline and len(fresh) == len(entries):\n"
    end_marker = "            # Oldest first. A permanently unavailable item is checkpointed and\n"
    if source.count(start_marker) != 1 or source.count(end_marker) != 1:
        raise RuntimeError("بلوک checkpoint در youtube_channels.py با نسخهٔ فعلی مطابقت ندارد.")

    start = source.index(start_marker)
    end = source.index(end_marker, start)
    replacement = '''            if not found_baseline and len(fresh) == len(entries):
                # TLP_KEEP_ARCHIVE_BASELINE_V1_3_6: a short RSS/feed response can
                # omit the activation checkpoint. Never move it forward silently.
                current_config = load_bot_config()
                should_warn = False
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug and not item.get("watch_baseline_missing_warned"):
                        item["watch_baseline_missing_warned"] = True
                        item["watch_baseline_missing_at"] = datetime.now(ZoneInfo("Asia/Tehran")).isoformat(timespec="seconds")
                        should_warn = True
                if should_warn:
                    ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                    if not ok:
                        raise RuntimeError("ثبت هشدار نقطه شروع کانال ناموفق بود: " + str(detail)[:300])
                    await _notify_owner(
                        bot,
                        "⚠️ نقطه شروع کانال " + html.quote(str(configured.get("handle") or slug))
                        + " در فهرست دریافتی یوتیوب پیدا نشد. برای جلوگیری از ردشدن ویدیوها، نقطه شروع جابه‌جا نشد. "
                        + "ربات پس از دریافت فهرست کامل دوباره تلاش می‌کند؛ وضعیت را با /channels بررسی کن."
                    )
                logger.warning(
                    "Checkpoint for %s is absent from %s returned uploads; keeping the previous baseline.",
                    slug, len(entries),
                )
                continue

            # The old checkpoint is visible again; clear a one-time warning.
            if found_baseline and configured.get("watch_baseline_missing_warned"):
                current_config = load_bot_config()
                for item in current_config.get("channels", []):
                    if item.get("slug") == slug:
                        item.pop("watch_baseline_missing_warned", None)
                        item.pop("watch_baseline_missing_at", None)
                ok, detail = await asyncio.to_thread(save_bot_config, current_config)
                if not ok:
                    raise RuntimeError("پاک‌کردن هشدار نقطه شروع کانال ناموفق بود: " + str(detail)[:300])

'''
    return source[:start] + replacement + source[end:], True


def _patch_monitor_module(source: str) -> tuple[str, bool]:
    if "TLP channel monitor v1.3.6 installed:" in source:
        return source, False
    for old_version in ("v1.3.5", "v1.3.4"):
        old = f"TLP channel monitor {old_version} installed:"
        if old in source:
            return source.replace(old, "TLP channel monitor v1.3.6 installed:", 1), True
    if "def install_channel_monitor(" in source:
        # Unknown but newer/customized module: do not rewrite unrelated source.
        return source, False
    raise RuntimeError("src/rubino_channel_monitor.py با ساختار مورد انتظار سازگار نیست.")


def _patch_help(source: str) -> tuple[str, bool]:
    old = "پایش کانال‌ها هر ۱۰ دقیقه انجام می‌شود؛"
    new = "پایش کانال‌ها هر ۵ دقیقه انجام می‌شود؛"
    if new in source:
        return source, False
    if source.count(old) != 1:
        raise RuntimeError("متن راهنمای فاصلهٔ پایش در telegram.py یکتا نیست.")
    return source.replace(old, new, 1), True


def main() -> int:
    runtime = ROOT / "src" / "rubino_runtime.py"
    archive = ROOT / "src" / "youtube_channels.py"
    telegram = ROOT / "src" / "telegram.py"
    monitor = ROOT / "src" / "rubino_channel_monitor.py"

    required = (runtime, archive, telegram, monitor)
    missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
    if missing:
        raise RuntimeError("فایل‌های لازم پیدا نشدند: " + ", ".join(missing))

    # Full preflight: compute all new contents before creating backups/writing.
    runtime_old = runtime.read_text(encoding="utf-8")
    archive_old = archive.read_text(encoding="utf-8")
    telegram_old = telegram.read_text(encoding="utf-8")
    monitor_old = monitor.read_text(encoding="utf-8")

    runtime_new, runtime_changed = _patch_runtime(runtime_old)
    archive_new, archive_changed = _patch_archive_checkpoint(archive_old)
    telegram_new, telegram_changed = _patch_help(telegram_old)
    monitor_new, monitor_changed = _patch_monitor_module(monitor_old)

    changes = []
    if runtime_changed:
        changes.append((runtime, runtime_new))
    if archive_changed:
        changes.append((archive, archive_new))
    if telegram_changed:
        changes.append((telegram, telegram_new))
    if monitor_changed:
        changes.append((monitor, monitor_new))

    # Explicit safety assertion: no computed target may be inside the workflows folder.
    workflow_root = (ROOT / ".github" / "workflows").resolve()
    for target, _ in changes:
        if workflow_root == target.resolve() or workflow_root in target.resolve().parents:
            raise RuntimeError("تلاش برای تغییر GitHub Workflow مسدود شد؛ هیچ فایلی تغییر نکرد.")

    backed_up = []
    try:
        for target, _ in changes:
            _backup(target)
            backed_up.append(target)
        for target, content in changes:
            _atomic_write(target, content)

        # Ensure the 5-minute override is effective even though the workflow's
        # YOUTUBE_CHANNEL_POLL_SECONDS value remains untouched at 600.
        if "_tlp_monitor_os.environ[\"YOUTUBE_CHANNEL_POLL_SECONDS\"] = \"300\"" not in runtime.read_text(encoding="utf-8"):
            raise RuntimeError("اعمال مقدار ۵ دقیقه در runtime تأیید نشد.")

        print(f"SUCCESS: TLP Rubino channel monitor v{VERSION} installed.")
        print("- polling interval is set to 300 seconds from Python runtime; workflow YAML unchanged")
        print("- archive activation checkpoint is not silently advanced when missing from a short feed")
        print("- monitor module reports version 1.3.6")
        print("- manual commands /rubino_check and /rubino_watch remain available")
        print("- only these Python files may change: " + (", ".join(str(p.relative_to(ROOT)) for p, _ in changes) or "none"))
        print("- NO file under .github/workflows was opened, edited, backed up, or staged")
        print("- v1.3.6 backups were created only next to changed Python source files")
        return 0
    except BaseException:
        # Roll back source writes if any write/verification unexpectedly fails.
        for target in reversed(backed_up):
            backup = target.with_name(target.name + f".pre_tlp_channel_monitor_v{VERSION}.bak")
            if backup.exists():
                shutil.copy2(backup, target)
        raise


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: نصب کامل نشد و فایل‌های کد به نسخهٔ پشتیبان بازگردانده شدند: {type(exc).__name__}: {exc}")
        raise SystemExit(1)
