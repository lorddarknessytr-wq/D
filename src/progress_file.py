"""InputFile implementation that reports real Telegram upload read progress."""
from __future__ import annotations

from pathlib import Path
from typing import Awaitable, Callable

from aiogram.types import InputFile


class ProgressFSInputFile(InputFile):
    def __init__(
        self,
        path: str | Path,
        progress_callback: Callable[[int], Awaitable[None]],
        *,
        start_percent: int = 70,
        end_percent: int = 99,
        chunk_size: int = 256 * 1024,
    ) -> None:
        self.path = Path(path)
        self.progress_callback = progress_callback
        self.start_percent = max(0, min(99, int(start_percent)))
        self.end_percent = max(self.start_percent, min(99, int(end_percent)))
        super().__init__(filename=self.path.name, chunk_size=chunk_size)

    async def read(self, bot):
        total = max(self.path.stat().st_size, 1)
        sent = 0
        last_reported = -1
        with self.path.open("rb") as stream:
            while True:
                chunk = stream.read(self.chunk_size)
                if not chunk:
                    break
                sent += len(chunk)
                percent = self.start_percent + int(
                    (self.end_percent - self.start_percent) * min(sent / total, 1.0)
                )
                if percent != last_reported:
                    await self.progress_callback(percent)
                    last_reported = percent
                yield chunk
