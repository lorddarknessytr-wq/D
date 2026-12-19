"""Run-time limit for GitHub Actions: stop near 5h58m without a gap before the next run.

Timeline (measured from the job start, JOB_START_EPOCH):
  stop_after - 600s : start the NEXT run now (workflow_dispatch). It waits in the concurrency queue
                      and begins the moment this run ends, so there is almost no downtime.
  stop_after        : check whether a download / commit is still in progress and let it finish
                      (up to BOT_DRAIN_SECONDS), then stop polling cleanly.
Unfinished downloads are resumed by the next run through the saved checkpoints.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request


def dispatch_next_run() -> tuple[bool, str]:
    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    repo = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    ref = (os.getenv("GITHUB_REF_NAME") or "main").strip()
    workflow = os.getenv("BOT_WORKFLOW_FILE", "telegram-bot.yml")
    if not token or not repo:
        return False, "GITHUB_TOKEN/GITHUB_REPOSITORY در دسترس نیست"
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
        data=json.dumps({"ref": ref}).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status in (200, 201, 204), f"HTTP {response.status}"
    except Exception as exc:  # network / permission problems must never stop the bot
        return False, str(exc)[:200]


async def wait_until_stop(logger) -> None:
    started = float(os.getenv("JOB_START_EPOCH") or time.time())
    stop_after = max(900, int(os.getenv("BOT_STOP_AFTER_SECONDS", "21420") or 21420))  # 5h57m
    drain = max(0, int(os.getenv("BOT_DRAIN_SECONDS", "90") or 90))
    deadline = started + stop_after
    dispatched = False
    attempts = 0
    while time.time() < deadline:
        if not dispatched and attempts < 5 and time.time() >= deadline - 600:
            attempts += 1
            dispatched, detail = await asyncio.to_thread(dispatch_next_run)
            logger.info("Next run dispatch: %s (%s)", "OK" if dispatched else "failed", detail)
            if not dispatched:
                await asyncio.sleep(30)
        await asyncio.sleep(min(20, max(1, deadline - time.time())))
    logger.info("Run limit reached; checking for work still in progress before stopping")
    from src.downloader import active_operations
    from src.repository import _STORAGE_LOCK
    end = time.time() + drain
    while active_operations() > 0 and time.time() < end:
        await asyncio.sleep(3)
    if active_operations() > 0:
        logger.warning("Stopping with %s operation(s) unfinished; checkpoints resume them next run", active_operations())

    def _wait_commits() -> None:
        if _STORAGE_LOCK.acquire(timeout=max(5, int(end - time.time()) + 30)):
            _STORAGE_LOCK.release()

    await asyncio.to_thread(_wait_commits)
