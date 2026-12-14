#!/usr/bin/env python3
"""Install TLP Rubino channel monitor v1.3.5 without replacing user data."""
from __future__ import annotations
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.3.5"
HOOK = "    _install_channel_seed_cursor_fix(pipeline)\n"
INSERT = (
    HOOK
    + "    from src.rubino_channel_monitor import install_channel_monitor\n"
    + "    install_channel_monitor(pipeline)\n"
)


def backup(path: Path) -> None:
    target = path.with_name(path.name + f".pre_tlp_channel_monitor_v{VERSION}.bak")
    if not target.exists():
        shutil.copy2(path, target)


def patch_archive_checkpoint(source: str) -> tuple[str, bool]:
    """Never re-anchor an archive watcher when its baseline is absent from a short feed."""
    start_marker = "            if not found_baseline and len(fresh) == len(entries):\n"
    end_marker = "            # Oldest first. A permanently unavailable item is checkpointed and\n"
    if "TLP_KEEP_ARCHIVE_BASELINE_V1" in source:
        return source, False
    if source.count(start_marker) != 1 or source.count(end_marker) != 1:
        raise SystemExit("بلوک checkpoint در youtube_channels.py با نسخهٔ فعلی مطابقت ندارد؛ قبل از هر تغییری نصب متوقف شد.")
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    replacement = '''            if not found_baseline and len(fresh) == len(entries):
                # TLP_KEEP_ARCHIVE_BASELINE_V1: a short RSS result may omit the
                # activation checkpoint. Never advance it silently and lose backlog.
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
                        "⚠️ نقطه شروع کانال " + html.quote(str(configured.get("handle") or slug)) +
                        " در فهرست دریافتی یوتیوب پیدا نشد. برای جلوگیری از رد شدن یا واردکردن تاریخچه اشتباه، نقطه شروع جابه‌جا نشد. "
                        "ربات پس از دریافت فهرست کامل دوباره تلاش می‌کند؛ وضعیت را با /channels بررسی کن."
                    )
                logger.warning(
                    "Checkpoint for %s is absent from %s returned uploads; keeping the previous baseline.",
                    slug, len(entries),
                )
                continue

            # If the checkpoint becomes visible again, clear the one-time warning.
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


def main() -> int:
    runtime = ROOT / "src" / "rubino_runtime.py"
    archive = ROOT / "src" / "youtube_channels.py"
    workflow = ROOT / ".github" / "workflows" / "telegram-bot.yml"
    module = ROOT / "src" / "rubino_channel_monitor.py"
    telegram = ROOT / "src" / "telegram.py"
    required = [runtime, archive, workflow, module, telegram]
    if any(not path.is_file() for path in required):
        raise SystemExit("ساختار پروژه کامل نیست؛ هیچ فایلی تغییر نکرد.")

    runtime_text = runtime.read_text(encoding="utf-8")
    archive_text = archive.read_text(encoding="utf-8")
    workflow_text = workflow.read_text(encoding="utf-8")
    telegram_text = telegram.read_text(encoding="utf-8")

    # Full preflight before touching any file.
    runtime_change = "install_channel_monitor(pipeline)" not in runtime_text
    if runtime_change and runtime_text.count(HOOK) != 1:
        raise SystemExit("محل نصب runtime با نسخه فعلی سازگار نیست؛ هیچ فایلی تغییر نکرد.")
    archive_new, archive_change = patch_archive_checkpoint(archive_text)
    workflow_old = "YOUTUBE_CHANNEL_POLL_SECONDS: '600'"
    workflow_new = "YOUTUBE_CHANNEL_POLL_SECONDS: '300'"
    if workflow_old in workflow_text and workflow_text.count(workflow_old) != 1:
        raise SystemExit("مقدار فاصله اسکن در workflow یکتا نیست؛ هیچ فایلی تغییر نکرد.")
    if workflow_old not in workflow_text and workflow_new not in workflow_text:
        raise SystemExit("مقدار YOUTUBE_CHANNEL_POLL_SECONDS در workflow پیدا نشد؛ هیچ فایلی تغییر نکرد.")
    help_old = "پایش کانال‌ها هر ۱۰ دقیقه انجام می‌شود؛"
    help_new = "پایش کانال‌ها هر ۵ دقیقه انجام می‌شود؛"
    if help_old not in telegram_text and help_new not in telegram_text:
        raise SystemExit("متن راهنمای فاصله اسکن در telegram.py پیدا نشد؛ هیچ فایلی تغییر نکرد.")

    # Back up every file first, then apply the already-validated changes.
    changed_paths = []
    if runtime_change:
        backup(runtime)
        runtime.write_text(runtime_text.replace(HOOK, INSERT, 1), encoding="utf-8")
        changed_paths.append("src/rubino_runtime.py")
    if archive_change:
        backup(archive)
        archive.write_text(archive_new, encoding="utf-8")
        changed_paths.append("src/youtube_channels.py")
    if workflow_old in workflow_text:
        backup(workflow)
        workflow.write_text(workflow_text.replace(workflow_old, workflow_new, 1), encoding="utf-8")
        changed_paths.append(".github/workflows/telegram-bot.yml")
    if help_old in telegram_text:
        backup(telegram)
        telegram.write_text(telegram_text.replace(help_old, help_new, 1), encoding="utf-8")
        changed_paths.append("src/telegram.py")

    if changed_paths:
        for item in changed_paths:
            print("✅ تغییر محدود و backupشده:", item)
    else:
        print("ℹ️ تغییرات نصب قبلاً اعمال شده‌اند؛ فایل اجرایی دیگری بازنویسی نشد.")
    print("✅ نصب v" + VERSION + " کامل شد.")
    print("فایل‌های control/state، bot_config، نشست، توکن، تنظیمات و آرشیو ویدیو دست‌نخورده ماندند.")
    print("فرمان‌ها: /rubino_watch، /rubino_check، /channels، /checkchannels")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
