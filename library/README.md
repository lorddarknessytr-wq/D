# TLP Downloader runtime library

All reusable runtime files are placed under this folder during GitHub Actions runs.

- `venv-bot/`: installed Python packages for the Telegram + Rubika bot.
- `venv-download/`: installed Python packages for the manual YouTube download workflow.
- `pip-cache/`: pip wheels/downloads, reused when a dependency change requires rebuilding a venv.
- `bin/`: FFmpeg, FFprobe and Deno executables.
- `deno-cache/`: Deno modules used by yt-dlp.
- `openmoderate/`, `torch/`, `huggingface/`, `cache/`: moderation model files and framework caches.

The large contents are not committed to Git. Each GitHub Actions workflow restores the matching cache, checks installed versions, installs only if required, and saves each completed stage immediately. GitHub-hosted runners are temporary, so Actions Cache provides persistence between runs; GitHub may evict old caches according to its retention and storage policies.
