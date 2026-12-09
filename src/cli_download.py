"""CLI entry point used by the manual GitHub Actions download workflow."""

import argparse
import os
from pathlib import Path

from src.downloader import SUPPORTED_QUALITIES, download_video


def main() -> None:
    parser = argparse.ArgumentParser(description="Download one YouTube video")
    parser.add_argument("--url", default=os.getenv("YOUTUBE_URL"), required=False)
    parser.add_argument(
        "--quality",
        default=os.getenv("VIDEO_QUALITY", "720"),
        choices=[str(value) for value in SUPPORTED_QUALITIES],
    )
    args = parser.parse_args()

    if not args.url:
        parser.error("--url or YOUTUBE_URL is required")

    output_dir = Path("downloads")
    output_dir.mkdir(parents=True, exist_ok=True)
    file_path = download_video(args.url, int(args.quality), output_dir)
    print(f"DOWNLOAD_COMPLETE={file_path}")
    print(f"FILE_SIZE={file_path.stat().st_size}")


if __name__ == "__main__":
    main()
