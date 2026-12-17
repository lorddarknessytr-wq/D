from __future__ import annotations

import asyncio
import os
import logging
import sys

# Install reliability patches before importing the Rubino router/worker.
# This restores one-new-message-per-inline-button, serializes Git pushes,
# keeps the Telegram cursor local, and enables progress reporting.
from src.rubino_runtime import install_runtime_patches

install_runtime_patches()

# Enable the Rubino YouTube channel monitor after the runtime wrappers are in
# place and before the dispatch-loop entrypoint or Telegram routers are imported.
# This activates five-minute discovery, full uploads-playlist scanning,
# queued discovery while a Runflare publication is pending, and owner commands.
from src.rubino_channel_monitor import install_channel_monitor
import src.rubino_pipeline as _rubino_pipeline

install_channel_monitor(_rubino_pipeline)

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from src.branding import branding_request_middleware
from src.callbacks import callback_ack_middleware
from src.config import TOKEN, validate_config
from src.repository import flush_platform_states
from src.rubino_control import load_control as load_rubino_control
from src.rubino_control import router as rubino_router
from src.rubino_admin import router as rubino_admin_router
from src.rubino_progress import rubino_status_loop, run_pipeline_with_progress
from src.rubino_pipeline import rubino_dispatch_loop
from src.telegram import rt as telegram_router
from src.youtube_channels import watcher_loop

logger = logging.getLogger(__name__)


async def _state_flush_loop() -> None:
    while True:
        await asyncio.sleep(300)
        try:
            ok, detail = await asyncio.to_thread(flush_platform_states)
            if not ok:
                logger.warning("State files could not be pushed to GitHub: %s", detail)
        except Exception:
            logger.exception("Periodic state persistence failed")


async def main() -> None:
    validate_config()
    dispatcher = Dispatcher()
    # Answer every inline callback immediately; long GitHub operations must never
    # hold Telegram callback queries open until Telegram expires them.
    dispatcher.callback_query.outer_middleware(callback_ack_middleware)
    bot = Bot(
        token=TOKEN,
        timeout=180,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    bot.session.middleware(branding_request_middleware)
    # All queue, channel, quality, caption and recovery management runs in
    # Telegram + GitHub Actions. Runflare is the only Rubino publishing worker.
    # The old src.rubika module is retained in the repository for compatibility,
    # but its independent MAXRubika polling thread is intentionally not started.
    from src.log_group import router as log_group_router
    dispatcher.include_router(log_group_router)
    dispatcher.include_router(rubino_admin_router)
    dispatcher.include_router(rubino_router)
    dispatcher.include_router(telegram_router)

    # The runtime module replaces the ordinary pipeline loop with its own
    # resilient dispatcher. Run the first YouTube discovery explicitly here,
    # before starting that worker, so startup scanning cannot be skipped by
    # a paused Runflare state or by the runtime loop's pending-upload gate.
    try:
        startup_control = await asyncio.to_thread(load_rubino_control)
        logger.info("Starting immediate YouTube channel discovery before background workers")
        await _rubino_pipeline._prepare_next_channel_job(bot, startup_control)
        logger.info("Immediate YouTube channel discovery pass completed")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("Immediate YouTube channel discovery failed during startup")
        try:
            await _rubino_pipeline._notify_owner(
                bot,
                "❌ بررسی اولیه کانال یوتیوب هنگام روشن‌شدن ربات ناموفق بود.\n"
                f"جزئیات: {type(exc).__name__}: {exc}"[:900],
            )
        except Exception:
            logger.exception("Could not report startup scan failure to owner")

    watcher = asyncio.create_task(watcher_loop(bot), name="youtube-channel-watcher")
    state_flusher = asyncio.create_task(_state_flush_loop(), name="platform-state-flusher")
    rubino_status = asyncio.create_task(rubino_status_loop(bot), name="rubino-status-forwarder")
    # The wrapper installs download hooks before the worker starts. A single
    # progress bubble is edited through every step of each job.
    rubino_dispatch = asyncio.create_task(
        run_pipeline_with_progress(bot, rubino_dispatch_loop),
        name="rubino-github-preparation",
    )
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        async def _graceful_stop() -> None:
            # Stop before GitHub's 6h job limit; an external scheduler starts the next run.
            limit = max(600, int(os.getenv("BOT_MAX_RUNTIME_SECONDS", "21300") or 21300))
            await asyncio.sleep(limit)
            logger.info("Maximum runtime reached (%ss); shutting down cleanly for the next scheduled run", limit)
            await dispatcher.stop_polling()

        async def _alert_pump() -> None:
            """Session-problem alerts -> owner PM; one startup summary of the upload queue -> log group."""
            import json as _json
            from pathlib import Path as _Path
            from src.alerts import pop_alerts
            from src.log_router import to_group
            from src.rubino_progress import _owner_id
            await asyncio.sleep(20)
            try:
                control = _json.loads((_Path(__file__).resolve().parent / "rubino" / "control.json").read_text(encoding="utf-8"))
                waiting = [j for j in control.get("jobs", []) if isinstance(j, dict) and j.get("status") in {"queued", "ready"}]
                if waiting:
                    titles = "\n".join(f"• {str(j.get('title') or j.get('youtube_id'))[:70]}" for j in waiting[:5])
                    more = f"\n… و {len(waiting) - 5} ویدیوی دیگر" if len(waiting) > 5 else ""
                    await to_group(bot, f"📥 {len(waiting)} ویدیو در صف قرار گرفتند و در حال آپلود هستند:\n{titles}{more}", "#صف_آپلود")
            except Exception:
                logger.exception("Startup queue summary failed")
            while True:
                for text in pop_alerts():
                    owner = await asyncio.to_thread(_owner_id)
                    if owner:
                        try:
                            await bot.send_message(owner, "#خطا\n" + text)
                        except Exception:
                            logger.exception("Could not send alert to owner")
                await asyncio.sleep(30)

        pump = asyncio.create_task(_alert_pump(), name="alert-pump")
        stopper = asyncio.create_task(_graceful_stop(), name="runtime-limit")
        try:
            await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
        finally:
            stopper.cancel()
            pump.cancel()
    finally:
        for task in (watcher, state_flusher, rubino_status, rubino_dispatch):
            task.cancel()
        for task in (watcher, state_flusher, rubino_status, rubino_dispatch):
            try:
                await task
            except asyncio.CancelledError:
                pass
        try:
            ok, detail = await asyncio.to_thread(flush_platform_states)
            if not ok:
                logger.warning("Final state persistence failed: %s", detail)
        except Exception:
            logger.exception("Final state persistence failed")
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    asyncio.run(main())
