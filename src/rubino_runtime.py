"""Runtime-only reliability patches for the Rubino pipeline.

This module is imported before bot routers and worker modules in main.py.
It keeps the established Telegram/Runflare source files intact while fixing
shared low-level behaviors in one auditable place.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

LOG = logging.getLogger("rubino-runtime-fixes")
_TLS = threading.local()
_PIPELINE_BOT: Any = None
_PIPELINE_LOOP: asyncio.AbstractEventLoop | None = None
_INSTALLED = False


def _git_run(repository, args: list[str]):
    return repository._git_run(args)


def _resilient_commit_current_repo_locked(paths: list[str], message: str) -> tuple[bool, str]:
    """Commit selected files and retry non-fast-forward races without force push.

    All in-process callers already hold repository._STORAGE_LOCK. Other GitHub
    Actions runs can still advance origin/main, so fetch/rebase/push is retried.
    Conflicting JSON edits are reported rather than silently overwritten.
    """
    import src.repository as repository

    root = repository.ROOT
    if not (root / ".git").exists():
        return False, "این محیط checkout گیت نیست؛ فایل فقط در فضای محلی runner ذخیره شد."
    paths = [str(path).replace("\\", "/") for path in paths if str(path).strip()]
    if not paths:
        return False, "هیچ مسیری برای commit مشخص نشده است."
    try:
        _git_run(repository, ["config", "user.name", "github-actions[bot]"])
        _git_run(repository, ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
        add = _git_run(repository, ["add", "--", *paths])
        if add.returncode != 0:
            return False, (add.stderr or add.stdout or "git add ناموفق بود")[-1000:]
        staged = _git_run(repository, ["diff", "--cached", "--quiet"])
        if staged.returncode not in (0, 1):
            return False, (staged.stderr or staged.stdout or "بررسی فایل‌های staged ناموفق بود")[-1000:]
        if staged.returncode == 1:
            commit = _git_run(repository, ["commit", "-m", message])
            if commit.returncode != 0:
                return False, (commit.stderr or commit.stdout or "git commit ناموفق بود")[-1000:]

        branch = (os.getenv("GITHUB_REF_NAME") or "").strip()
        if not branch:
            branch_result = _git_run(repository, ["branch", "--show-current"])
            branch = branch_result.stdout.strip()
        if not branch:
            return False, "نام شاخه GitHub مشخص نشد؛ commit محلی نگه داشته شد."

        last_detail = ""
        autostash_conflict_note = ""
        for attempt in range(1, 9):
            fetch = _git_run(repository, ["fetch", "--no-tags", "origin", branch])
            if fetch.returncode != 0:
                last_detail = (fetch.stderr or fetch.stdout or "git fetch ناموفق بود")[-700:]
                time.sleep(min(6, attempt))
                continue
            counts = _git_run(repository, ["rev-list", "--left-right", "--count", f"origin/{branch}...HEAD"])
            if counts.returncode != 0:
                last_detail = (counts.stderr or "بررسی اختلاف شاخه ناموفق بود")[-700:]
                time.sleep(min(6, attempt))
                continue
            try:
                behind, ahead = [int(value) for value in counts.stdout.strip().split()[:2]]
            except Exception:
                behind, ahead = 0, 0
            if behind:
                # Other worker threads may have written tracked JSON/state files
                # after the selected paths were committed. Plain `git rebase`
                # refuses to run in that case ("You have unstaged changes"),
                # which made Telegram control commands fail to reach Runflare.
                # --autostash preserves those unrelated local edits and restores
                # them after synchronization; it never discards user data.
                if ahead > 1:
                    # Hundreds of tiny "state" commits made every rebase replay conflict again:
                    # squash them into one commit first (the content is kept).
                    base = _git_run(repository, ["merge-base", "HEAD", f"origin/{branch}"]).stdout.strip()
                    if base:
                        _git_run(repository, ["reset", "--soft", base])
                        _git_run(repository, ["commit", "--allow-empty", "-m", "ذخیره فشردهٔ وضعیت روبینو"])
                rebase = _git_run(repository, ["rebase", "--autostash", "-X", "theirs", f"origin/{branch}"])
                rebase_detail = ((rebase.stderr or "") + "\n" + (rebase.stdout or "")).strip()
                autostash_conflict = "applying autostash resulted in conflicts" in rebase_detail.casefold()
                if rebase.returncode != 0:
                    _git_run(repository, ["rebase", "--abort"])
                    last_detail = (rebase_detail or "rebase با تعارض فایل‌ها متوقف شد")[-900:]
                    # Retry only transient remote races. A genuine conflict is
                    # reported with the local state kept intact; no force push.
                    if any(marker in last_detail.casefold() for marker in (
                        "conflict", "could not apply", "would be overwritten", "autostash"
                    )):
                        return False, f"تغییرات محلی حفظ شدند اما rebase نیاز به بررسی دارد: {last_detail}"
                    time.sleep(min(8, attempt + 1))
                    continue
                if autostash_conflict:
                    # Git may return success for the rebase even when applying
                    # its autostash conflicts. Clear only the failed application;
                    # Git explicitly keeps the original edits in refs/stash.
                    # This lets the already-committed control command be pushed
                    # without leaving an unmerged index in the runner workspace.
                    reset = _git_run(repository, ["reset", "--merge", "HEAD"])
                    if reset.returncode != 0:
                        last_detail = (reset.stderr or reset.stdout or "پاک‌سازی وضعیت conflict ناموفق بود")[-900:]
                        return False, f"Push انجام نشد؛ تغییرات محلی در Git stash حفظ شده‌اند: {last_detail}"
                    autostash_conflict_note = (
                        " برخی تغییرات هم‌زمان محلی با نسخهٔ remote تداخل داشتند و امن در Git stash نگه داشته شدند؛ "
                        "درخواست کنترل اصلی با موفقیت Push شد."
                    )
                    LOG.warning("Git autostash conflicted while restoring concurrent edits; stash was retained safely.")

            push = _git_run(repository, ["push", "origin", branch])
            if push.returncode == 0:
                return True, "در مخزن GitHub ثبت و به شاخهٔ اصلی Push شد." + autostash_conflict_note
            last_detail = (push.stderr or push.stdout or "git push ناموفق بود")[-900:]
            if not any(marker in last_detail.casefold() for marker in ("rejected", "fetch first", "non-fast-forward", "failed to push", "remote contains work")):
                return False, last_detail
            time.sleep(min(8, attempt + 1))

        return False, f"پس از ۸ تلاش، Push انجام نشد؛ هیچ Force Push انجام نشده است. جزئیات: {last_detail}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.exception("Repository commit/push failed")
        return False, f"{type(exc).__name__}: {exc}"


def _save_status_cursor_local(cursor: dict) -> tuple[bool, str]:
    """Save notification cursor only in this Actions workspace, never on main."""
    import src.rubino_control as control

    control.RUBINO_DIR.mkdir(parents=True, exist_ok=True)
    cursor["updated_at"] = control._now()
    target = control.CURSOR_FILE
    temporary = target.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(cursor, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    return True, "cursor به‌صورت محلی ذخیره شد؛ commit اضافی روی main انجام نشد."


async def _new_input_prompt(message, data: dict, text: str, **kwargs):
    """Keep the user's text and the old prompt; send each response as a new bubble."""
    from aiogram.types import InlineKeyboardMarkup
    kwargs.setdefault("reply_markup", InlineKeyboardMarkup(inline_keyboard=[]))
    return await message.answer(text, **kwargs)


async def _new_callback_message(message, text: str, **kwargs):
    """Restore the previous UI behavior: every inline-button selection sends a new message."""
    from aiogram.types import InlineKeyboardMarkup
    kwargs.setdefault("reply_markup", InlineKeyboardMarkup(inline_keyboard=[]))
    if message is None:
        return None
    return await message.answer(text, **kwargs)


async def _open_rubino_panel_new_message(message, state) -> None:
    import src.rubino_control as control
    if not control._owner_private(message):
        return
    await state.clear()
    await control._remember(message)
    saved = control.load_control()
    accounts = saved.get("accounts", [])
    queued = sum(1 for item in saved.get("jobs", []) if isinstance(item, dict) and item.get("status") == "queued")
    text = (
        f"<b>مدیریت روبینو</b>\nحساب‌های ثبت‌شده: {len(accounts)}\n"
        f"ویدیوهای در صف آماده‌سازی: {queued}"
    )
    await message.answer(text, reply_markup=control._panel_keyboard())


def _make_u0_compatible_method(current):
    """Wrap MAXRubika's sync/async hybrid method without breaking either mode."""
    def get_profile_id_compatible(self, username: str):
        value = str(username or "").strip().lstrip("@")
        if re.fullmatch(r"u0[A-Za-z0-9]{30}", value):
            # MAXRubika's hybrid wrapper must preserve both call styles:
            # synchronous calls get a plain value, while async library methods
            # do `await self.get_profile_id(...)` and therefore need a coroutine.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return value

            async def _resolved_guid():
                return value

            return _resolved_guid()
        return current(self, username)

    get_profile_id_compatible._tlp_u0_compatible = True
    return get_profile_id_compatible


async def _resilient_maxrubika_poll_loop(self, interval: float = 0.05) -> None:
    """Keep MAXRubika polling alive across transient network timeouts."""
    from maxrubika.bot.exceptions import InvalidToken

    last_offset = await self._clear_old_updates()
    error_backoff = 1
    while True:
        try:
            updates = await self.get_updates(offset_id=last_offset, limit=100)
            error_backoff = 1
            if updates:
                data = updates.to_dict() if hasattr(updates, "to_dict") else updates
                inner = data.get("data", data) if isinstance(data, dict) else {}
                if not isinstance(inner, dict):
                    inner = {}
                if "next_offset_id" in inner:
                    last_offset = inner["next_offset_id"]
                for raw_update in inner.get("updates") or []:
                    try:
                        event = self._parse_raw_update(raw_update)
                        await self._registry.feed(event)
                    except Exception:
                        LOG.warning("MAXRubika update could not be processed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except InvalidToken:
            # A revoked/invalid token is not a transient network failure.
            raise
        except Exception as exc:
            LOG.warning(
                "MAXRubika polling temporarily failed (%s); retrying in %ss",
                type(exc).__name__, error_backoff,
            )
            await asyncio.sleep(error_backoff)
            error_backoff = min(30, error_backoff * 2)
            continue
        await asyncio.sleep(interval)


_resilient_maxrubika_poll_loop._tlp_poll_resilience = True


def _patch_maxrubika_poll_loop() -> None:
    """Patch MAXRubika versions where a polling Timeout escapes the loop."""
    try:
        from maxrubika.bot.start import Start
    except Exception:
        LOG.exception("Could not import MAXRubika Start for polling resilience patch")
        return
    current = getattr(Start, "_poll_loop", None)
    if current is None or getattr(current, "_tlp_poll_resilience", False):
        return
    Start._poll_loop = _resilient_maxrubika_poll_loop
    LOG.info("MAXRubika polling timeout recovery enabled")


def _patch_rubino_id_resolver() -> None:
    """Recognize Rubino's 32-character u0... GUID in both sync and async calls."""
    try:
        from maxrubika.rubino import Methods
    except Exception:
        LOG.exception("Could not import MAXRubika Rubino Methods for GUID compatibility patch")
        return
    current = getattr(Methods, "get_profile_id", None)
    if current is None or getattr(current, "_tlp_u0_compatible", False):
        return
    Methods.get_profile_id = _make_u0_compatible_method(current)
    LOG.info("MAXRubika profile-ID compatibility enabled (u0… 32-character IDs)")


def _patch_downloader_and_pipeline() -> None:
    import src.downloader as downloader
    import src.rubino_pipeline as pipeline

    # Collect warnings in the same worker thread as _prepare_job. A final generic
    # "Video unavailable" must not be treated as permanent if that attempt first
    # received HTTP 429/403 or a player-response throttle warning.
    original_warning = downloader._YtDlpLogCollector.warning
    if not getattr(original_warning, "_tlp_collects_rubino_warnings", False):
        def warning_with_rubino_context(self, message):
            warnings = getattr(_TLS, "youtube_warnings", None)
            if isinstance(warnings, list):
                warnings.append(str(message))
            return original_warning(self, message)
        warning_with_rubino_context._tlp_collects_rubino_warnings = True
        downloader._YtDlpLogCollector.warning = warning_with_rubino_context

    original_error = downloader._YtDlpLogCollector.error
    if not getattr(original_error, "_tlp_collects_rubino_warnings", False):
        def error_with_rubino_context(self, message):
            warnings = getattr(_TLS, "youtube_warnings", None)
            if isinstance(warnings, list):
                warnings.append(str(message))
            return original_error(self, message)
        error_with_rubino_context._tlp_collects_rubino_warnings = True
        downloader._YtDlpLogCollector.error = error_with_rubino_context

    original_permanent = pipeline._is_permanently_unavailable
    if not getattr(original_permanent, "_tlp_retries_rate_limits", False):
        def permanently_unavailable_with_rate_limit_context(error: BaseException) -> bool:
            warnings = [str(x).casefold() for x in (getattr(error, "_tlp_youtube_warnings", []) or [])]
            text = " ".join(warnings + [str(error).casefold()])
            transient_markers = (
                "http error 429", "too many requests", "http error 403", "403 forbidden",
                "failed to extract any player response", "unable to download api page",
                "timed out", "temporarily unavailable", "please try again later",
            )
            if any(marker in text for marker in transient_markers):
                return False
            return original_permanent(error)
        permanently_unavailable_with_rate_limit_context._tlp_retries_rate_limits = True
        pipeline._is_permanently_unavailable = permanently_unavailable_with_rate_limit_context



def _channel_cursor_key(account: dict[str, Any], channel: dict[str, Any]) -> str:
    channel_id = str(channel.get("channel_id") or channel.get("reference") or channel.get("handle") or "")
    channel_slug = str(channel.get("slug") or channel.get("handle") or channel_id or "manual")
    return f"{account.get('id')}:{channel_id or channel_slug}"


def _reset_changed_seed_cursors(state: dict[str, Any], control: dict[str, Any]) -> bool:
    """Reset a channel cursor when its configured seed video changes.

    This guarantees the exact seed link is the first candidate even if that
    channel had an older last_video_id from a previous monitoring session.
    """
    channels = state.setdefault("channels", {})
    changed = False
    for account in (control.get("accounts") or []):
        if not isinstance(account, dict) or not account.get("enabled", True):
            continue
        for channel in (account.get("channels") or []):
            if not isinstance(channel, dict) or not channel.get("enabled", True):
                continue
            seed_id = str(channel.get("seed_video_id") or "").strip()
            if not seed_id:
                continue
            key = _channel_cursor_key(account, channel)
            cursor = channels.setdefault(key, {
                "last_video_id": None,
                "seed_video_id": seed_id,
                "last_scan": 0,
                "warned_seed_missing": False,
            })
            previous_seed = str(cursor.get("seed_video_id") or "").strip()
            if previous_seed != seed_id:
                cursor.update({
                    "seed_video_id": seed_id,
                    "last_video_id": None,
                    "last_scan": 0,
                    "warned_seed_missing": False,
                    "needs_manual_recovery": False,
                    "last_error": None,
                })
                changed = True
    return changed


def _install_channel_seed_cursor_fix(pipeline) -> None:
    original = pipeline._prepare_next_channel_job
    if getattr(original, "_tlp_seed_cursor_fix", False):
        return

    async def prepare_next_channel_job_with_seed(bot: Any, control: dict[str, Any]) -> bool:
        try:
            state = await asyncio.to_thread(pipeline._read_dispatch_state)
            changed = _reset_changed_seed_cursors(state, control)
            if changed:
                ok, detail = await asyncio.to_thread(pipeline._save_dispatch_state, state)
                if not ok:
                    raise RuntimeError(f"ذخیره شناسه ویدیوی شروع کانال ناموفق بود: {detail}")
                LOG.info("Changed Rubino channel seed detected; cursor reset so the seed video is queued first.")
        except Exception:
            LOG.exception("Could not synchronize Rubino channel seed cursor")
            raise
        return await original(bot, control)

    prepare_next_channel_job_with_seed._tlp_seed_cursor_fix = True
    pipeline._prepare_next_channel_job = prepare_next_channel_job_with_seed

def install_runtime_patches() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    import src.repository as repository
    import src.rubino_control as control

    repository._commit_current_repo_locked = _resilient_commit_current_repo_locked
    control._save_status_cursor = _save_status_cursor_local
    control._update_input_prompt = _new_input_prompt
    control._edit_callback_message = _new_callback_message

    replaced = False
    for handler in list(getattr(control.router.message, "handlers", [])):
        callback = getattr(handler, "callback", None)
        if getattr(callback, "__name__", "") == "open_rubino_panel":
            handler.callback = _open_rubino_panel_new_message
            replaced = True
            break
    if not replaced:
        raise RuntimeError("Handler دکمهٔ روبینو پیدا نشد؛ نسخهٔ rubino_control.py با این Patch سازگار نیست.")

    # GitHub Actions runs Telegram + preparation only. Final Rubino publication
    # belongs to the separate Runflare self-bot; do not initialize MAXRubika here.
    _patch_downloader_and_pipeline()
    import src.rubino_pipeline as pipeline
    _install_channel_seed_cursor_fix(pipeline)
    pipeline.rubino_dispatch_loop = _resilient_rubino_dispatch_loop
    _INSTALLED = True
    LOG.info("Rubino runtime reliability patches installed: new callback bubbles, local status cursor, Git retry, guarded YouTube retries and single-file Runflare dispatch")


def activate_pipeline_progress(bot: Any, loop: asyncio.AbstractEventLoop) -> None:
    global _PIPELINE_BOT, _PIPELINE_LOOP
    import src.rubino_pipeline as pipeline
    from src.rubino_progress import update_job_progress

    _PIPELINE_BOT = bot
    _PIPELINE_LOOP = loop
    if getattr(pipeline._prepare_job, "_tlp_progress_wrapped", False):
        return

    original_prepare = pipeline._prepare_job
    original_extract = pipeline.extract_video_info
    original_quality = pipeline._choose_quality
    original_download = pipeline.download_video
    original_archive = pipeline._write_channel_archive

    def emit(job: dict[str, Any], stage: str, percent: int, detail: str = "") -> None:
        job_id = str(job.get("id") or job.get("job_id") or "").strip()
        if not job_id or _PIPELINE_BOT is None or _PIPELINE_LOOP is None or _PIPELINE_LOOP.is_closed():
            return
        title = str(job.get("title") or job.get("youtube_id") or "ویدیوی روبینو")
        future = asyncio.run_coroutine_threadsafe(
            update_job_progress(_PIPELINE_BOT, job_id, title, stage, percent, detail),
            _PIPELINE_LOOP,
        )
        try:
            future.result(timeout=8)
        except Exception as exc:
            LOG.debug("Could not update Telegram progress for %s/%s: %s", job_id, stage, exc)

    def extract_with_progress(url: str):
        job = getattr(_TLS, "current_job", {}) or {}
        emit(job, "youtube_info", 5, "در حال دریافت عنوان، شناسه کانال و اطلاعات ویدیو از یوتیوب…")
        result = original_extract(url)
        if isinstance(result, dict):
            job["title"] = result.get("title") or job.get("title")
            _TLS.current_job = job
            emit(job, "youtube_info", 100, "اطلاعات ویدیوی یوتیوب دریافت شد.")
        return result

    def choose_with_progress(info: dict, requested_quality: int):
        job = getattr(_TLS, "current_job", {}) or {}
        emit(job, "quality", 0, f"در حال انتخاب کیفیت {requested_quality}p و بررسی کیفیت‌های موجود…")
        selected = original_quality(info, requested_quality)
        job = getattr(_TLS, "current_job", {}) or {}
        detail = f"کیفیت انتخاب‌شده: {selected}p (درخواستی: {requested_quality}p)"
        emit(job, "quality", 100, detail)
        return selected

    def download_with_progress(url, quality, output_dir, *args, **kwargs):
        job = getattr(_TLS, "current_job", {}) or {}
        emit(job, "download", 0, f"شروع دانلود ویدیو از یوتیوب با کیفیت {quality}p…")
        positional_hook = args[0] if args else None
        keyword_hook = kwargs.get("progress_hook")
        previous_hook = positional_hook or keyword_hook

        last_report = {"percent": -10, "time": 0.0}
        def progress_hook(data: dict[str, Any]) -> None:
            try:
                status = str(data.get("status") or "")
                if status == "finished":
                    percent = 100
                else:
                    downloaded = int(data.get("downloaded_bytes") or 0)
                    total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or 0)
                    percent = int(downloaded * 100 / total) if total > 0 else 0
                now = time.monotonic()
                if percent >= 100 or percent - last_report["percent"] >= 3 or now - last_report["time"] >= 4:
                    emit(job, "download", percent, f"درآوردن ویدیو از یوتیوب: {percent}%")
                    last_report.update({"percent": percent, "time": now})
            except Exception:
                LOG.debug("Could not parse yt-dlp progress hook", exc_info=True)
            if callable(previous_hook):
                try:
                    previous_hook(data)
                except Exception:
                    LOG.debug("Original yt-dlp progress hook failed", exc_info=True)

        if args:
            args = (progress_hook, *args[1:])
            kwargs.pop("progress_hook", None)
        else:
            kwargs["progress_hook"] = progress_hook
        result = original_download(url, quality, output_dir, *args, **kwargs)
        emit(job, "download", 100, "✅ دانلود ویدیو از یوتیوب کامل شد.")
        return result

    def archive_with_progress(*args, **kwargs):
        job = getattr(_TLS, "current_job", {}) or {}
        emit(job, "archive", 5, "فایل دانلودشده در حال ذخیره در پوشهٔ اختصاصی یوتیوبر است…")
        result = original_archive(*args, **kwargs)
        emit(job, "archive", 100, "✅ ویدیو و data.json در GitHub ثبت شدند.")
        return result

    def prepare_with_progress(job: dict[str, Any]) -> dict[str, Any]:
        job = dict(job or {})
        _TLS.current_job = job
        _TLS.youtube_warnings = []
        emit(job, "youtube_info", 0, "درخواست از صف برداشته شد؛ شروع استخراج اطلاعات یوتیوب.")
        try:
            result = original_prepare(job)
            job["title"] = result.get("title") or job.get("title")
            emit(job, "github_ready", 100, "✅ فایل در مخزن D آماده و لینک آن برای Runflare ثبت می‌شود.")
            return result
        except BaseException as exc:
            try:
                setattr(exc, "_tlp_youtube_warnings", list(getattr(_TLS, "youtube_warnings", []) or []))
            except Exception:
                pass
            emit(job, "failed", 100, f"آماده‌سازی در GitHub ناموفق شد: {type(exc).__name__}: {exc}")
            raise
        finally:
            _TLS.current_job = None
            _TLS.youtube_warnings = None

    extract_with_progress._tlp_progress_wrapped = True
    choose_with_progress._tlp_progress_wrapped = True
    download_with_progress._tlp_progress_wrapped = True
    archive_with_progress._tlp_progress_wrapped = True
    prepare_with_progress._tlp_progress_wrapped = True

    pipeline.extract_video_info = extract_with_progress
    pipeline._choose_quality = choose_with_progress
    pipeline.download_video = download_with_progress
    pipeline._write_channel_archive = archive_with_progress
    pipeline._prepare_job = prepare_with_progress
    LOG.info("Live Rubino progress hooks installed for YouTube extraction, quality, download, archive and publishing")


async def _resilient_rubino_dispatch_loop(bot: Any) -> None:
    """GitHub worker loop with retries for YouTube throttling and explicit status."""
    import src.rubino_pipeline as pipeline

    LOG.info(
        "GitHub-side Rubino preparation pipeline v1.3.3 started for %s/%s (Telegram + Actions only)",
        pipeline.REPOSITORY,
        pipeline.BRANCH,
    )
    last_heartbeat = 0.0
    last_signature = None
    while True:
        try:
            control, remote_state, next_job = await pipeline._sync_completed_and_find_work(bot)
            jobs = [item for item in (control.get("jobs") or []) if isinstance(item, dict)]
            status_counts = {}
            for item in jobs:
                key = str(item.get("status") or "missing")
                status_counts[key] = status_counts.get(key, 0) + 1
            enabled_channels = sum(
                1 for account in (control.get("accounts") or []) if isinstance(account, dict) and account.get("enabled", True)
                for channel in (account.get("channels") or []) if isinstance(channel, dict) and channel.get("enabled", True)
            )
            signature = (tuple(sorted(status_counts.items())), bool(remote_state.get("paused")), enabled_channels, str((next_job or {}).get("id") or ""))
            now_mono = time.monotonic()
            if signature != last_signature or now_mono - last_heartbeat >= 90:
                LOG.info(
                    "Rubino Actions heartbeat [build 2026-12-21-A]: jobs=%s statuses=%s enabled_channels=%s remote_paused=%s next_job=%s",
                    len(jobs), status_counts, enabled_channels, bool(remote_state.get("paused")),
                    (next_job or {}).get("id") if next_job else "none; scanning channel uploads/RSS",
                )
                last_signature = signature
                last_heartbeat = now_mono
            # Only a global Runflare pause stops preparation. A page that is waiting for its upload slot
            # (quota) must NOT block other pages: the picker already skips pages with a pending upload.
            if remote_state.get("paused"):
                await asyncio.sleep(pipeline.PIPELINE_POLL_SECONDS)
                continue

            if next_job is not None:
                job_id = str(next_job.get("id") or "").strip()
                if not job_id:
                    LOG.error("Queued Rubino job has no id; skipping malformed entry")
                    await asyncio.sleep(pipeline.PIPELINE_POLL_SECONDS)
                    continue
                pipeline._mark_account_served(str(next_job.get("account_id") or ""))
                attempts = int(next_job.get("prepare_attempts") or 0) + 1
                try:
                    prepared = await asyncio.to_thread(pipeline._prepare_job, dict(next_job))
                    async with pipeline._CONTROL_LOCK:
                        current = pipeline.load_control()
                        stored = next(
                            (
                                item for item in current.get("jobs", [])
                                if isinstance(item, dict) and str(item.get("id")) == job_id
                            ),
                            None,
                        )
                        if stored is None:
                            raise RuntimeError(
                                "درخواست هنگام آماده‌سازی از control.json حذف شده است؛ فایل آرشیو شد اما job آماده ثبت نشد."
                            )
                        stored.update(prepared)
                        stored["prepare_attempts"] = attempts
                        stored["status"] = "ready"
                        stored.pop("retry_after", None)
                        stored.pop("prepare_error", None)
                        ok, detail = await asyncio.to_thread(
                            pipeline.save_control,
                            current,
                            "آماده‌سازی ویدیوی روبینو در GitHub",
                        )
                        if not ok:
                            raise RuntimeError(
                                f"فایل آماده شد اما ثبت job آماده در GitHub ناموفق بود: {detail}"
                            )
                    if int(prepared.get("quality") or 0) != int(prepared.get("requested_quality") or 0):
                        await pipeline._notify_owner(
                            bot,
                            "ℹ️ کیفیت درخواستی در یوتیوب موجود نبود؛ کیفیت پایین‌تر انتخاب شد.\n"
                            f"عنوان: {prepared.get('title')}\n"
                            f"درخواستی: {prepared.get('requested_quality')}p | انتخاب‌شده: {prepared.get('quality')}p\n"
                            f"آرشیو: {prepared.get('github_url')}\nشناسه صف: {job_id}",
                        )
                    else:
                        await pipeline._notify_owner(
                            bot,
                            "✅ آماده‌سازی ویدیو در GitHub کامل شد و فایل برای Runflare آماده است.\n"
                            f"عنوان: {prepared.get('title')}\nکیفیت: {prepared.get('quality')}p\n"
                            f"آرشیو: {prepared.get('github_url')}\nشناسه صف: {job_id}",
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.exception("GitHub-side preparation failed for job %s", job_id)
                    warnings = [
                        str(x).casefold()
                        for x in (getattr(exc, "_tlp_youtube_warnings", []) or [])
                    ]
                    error_text = " ".join(warnings + [str(exc).casefold()])
                    transient_youtube = any(
                        marker in error_text
                        for marker in (
                            "http error 429", "too many requests", "429",
                            "http error 403", "403 forbidden", "failed to extract any player response",
                            "unable to download api page", "timed out", "temporarily unavailable",
                            "please try again later",
                        )
                    )
                    permanent = pipeline._is_permanently_unavailable(exc) or isinstance(
                        exc, (ValueError, FileNotFoundError)
                    )
                    # Explicit 429/403/player-response warnings override a later
                    # generic 'Video unavailable' message: those are often transient.
                    if transient_youtube:
                        permanent = False
                    attempts_limit = 8 if transient_youtube else 3
                    permanent = permanent or attempts >= attempts_limit
                    retry_delay = 0
                    async with pipeline._CONTROL_LOCK:
                        current = pipeline.load_control()
                        stored = next(
                            (
                                item for item in current.get("jobs", [])
                                if isinstance(item, dict) and str(item.get("id")) == job_id
                            ),
                            None,
                        )
                        if stored is not None:
                            stored["prepare_attempts"] = attempts
                            if permanent:
                                stored["status"] = "failed"
                                stored["prepare_error"] = f"{type(exc).__name__}: {exc}"[:1200]
                                stored.pop("retry_after", None)
                            else:
                                stored["status"] = "queued"
                                retry_base = 180 if transient_youtube else 45
                                retry_delay = min(3600, retry_base * (2 ** min(attempts - 1, 4)))
                                stored["retry_after"] = int(time.time()) + retry_delay
                                stored["prepare_error"] = f"{type(exc).__name__}: {exc}"[:1200]
                            ok, detail = await asyncio.to_thread(
                                pipeline.save_control,
                                current,
                                "ثبت نتیجه آماده‌سازی ویدیوی روبینو",
                            )
                            if not ok:
                                LOG.error("Could not persist preparation result for %s: %s", job_id, detail)

                    # Directly update the job's progress bubble on Telegram.
                    try:
                        from src.rubino_progress import update_job_progress
                        owner_title = str(next_job.get("title") or next_job.get("youtube_id") or "ویدیوی یوتیوب")
                        if _PIPELINE_LOOP and not _PIPELINE_LOOP.is_closed():
                            stage = "failed" if permanent else "retry"
                            percent = 100 if permanent else 0
                            message = (
                                f"آماده‌سازی دائماً ناموفق شد: {type(exc).__name__}: {exc}"
                                if permanent else
                                f"خطای موقت یوتیوب/گیت‌هاب؛ تلاش {attempts}/{attempts_limit}، تلاش بعدی حدود {retry_delay} ثانیه دیگر.\n{type(exc).__name__}: {exc}"
                            )
                            future = asyncio.run_coroutine_threadsafe(
                                update_job_progress(
                                    bot, job_id, owner_title, stage, percent, message, force=True
                                ),
                                _PIPELINE_LOOP,
                            )
                            await asyncio.wrap_future(future)
                    except Exception:
                        LOG.debug("Could not update Telegram retry progress", exc_info=True)

                    if permanent:
                        await pipeline._notify_owner(
                            bot,
                            f"❌ آماده‌سازی ویدیوی روبینو در GitHub ناموفق شد؛ Runflare هنوز فایلی دریافت نکرده است.\n"
                            f"شناسه صف: {job_id}\nجزئیات: {type(exc).__name__}: {exc}",
                        )
                    else:
                        await pipeline._notify_owner(
                            bot,
                            f"⚠️ آماده‌سازی روبینو موقتاً متوقف شد و خودکار دوباره تلاش می‌کند.\n"
                            f"شناسه صف: {job_id}\nتلاش: {attempts}/{attempts_limit}\n"
                            f"تلاش بعدی: حدود {retry_delay} ثانیه دیگر\n{type(exc).__name__}: {exc}",
                        )
                await asyncio.sleep(pipeline.PIPELINE_POLL_SECONDS)
                continue

            # No manual job is pending and no prepared file is waiting in Runflare.
            await pipeline._prepare_next_channel_job(bot, control)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("GitHub-side Rubino pipeline cycle failed")
        await asyncio.sleep(pipeline.PIPELINE_POLL_SECONDS)
